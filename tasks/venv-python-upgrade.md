# Venv po upgradu Pythonu v OS (#208)

**Stav:** hotovo — 2026-12-12, #208 U42–U46, ověřeno na testovacím serveru

> **Výsledek (2026-12-12).** Verze 0.4.1. `venv_state` v `bin/shpd-mail`
> rozliší `missing` / `stale` / `broken` / `ok` a používají ho `install`,
> `upgrade`, `status`, `doctor` i datové verby (`require_venv` místo
> `have_venv`). Rada je všude `sudo shpd-mail upgrade`, protože
> restartuje target.
>
> Rozhodnutí navíc:
> - `pyvenv.cfg` bez čitelné verze (nebo neznámá verze `python3`) není
>   nikdy `stale`. Rozhoduje import, mazat se smí jen při jisté neshodě.
> - `broken` je i venv bez `bin/shipard-mail-router-admin` (dřívější
>   `have_venv`).
> - `status` při `stale` / `broken` vrací 1, při `missing` dál 0.
> - Opravný `upgrade` před restartem zavolá `systemctl reset-failed` pro
>   služby routeru.
> - Skript jde načíst přes `source` (guard na posledním řádku), testy
>   v `tests/unit/test_shpd_mail_venv.py` volají jednotlivé funkce.
>
> Na serveru: po `install` (bez restartu) se služby rozběhly samy díky
> `Restart=on-failure`. Simulace `stale` s příchozím commitem (oprava
> v `upgrade_after_pull`, tedy v novém skriptu) prošla také.

## Proč

Při prvním nasazení mimo testovací server (#208, komentář 2026-12-12)
router po upgradu OS na Ubuntu 26.04 skoro den padal. Upgrade vyměnil
systémový Python 3.12 za 3.14. `venv/bin/python` je symlink na
`/usr/bin/python3`, takže dál existoval a byl spustitelný, jen balíčky
ležely v `lib/python3.12/site-packages`. Proto všechny tři služby padaly
s `ModuleNotFoundError: mail_router` a Postfix vracel odesílatelům
dočasnou chybu.

`shpd-mail` to dnes nepozná:

- `ensure_venv` kontroluje jen `-x "$VENV_DIR/bin/python"`. Hlásí „venv
  exists“ a `install` pak pustí `pip install` do venvu, který neodpovídá
  interpretu.
- `have_venv` kontroluje jen spustitelný `shipard-mail-router-admin`.
- `doctor` sice selže na `import mail_router`, ale neřekne proč
  a doporučí `install`, který venv neopraví.
- `upgrade` venv nekontroluje vůbec. Bez nových commitů skončí „Already
  up to date“.

Upgrade OS mezi LTS verzemi tohle udělá vždy. Venv nenese žádná data,
takže oprava je bezpečná: smazat a vytvořit znovu.

## Upřesnění (U42–U46)

- **U42 — stav venvu na jednom místě.** Funkce (např. `venv_state`) vrací
  `missing` / `stale` / `broken` / `ok` a používají ji `ensure_venv`,
  `have_venv` (nebo její volající), `status`, `doctor` i `upgrade`.
  - `missing`: chybí adresář venvu nebo `bin/python`.
  - `stale`: verze z `pyvenv.cfg` (klíč `version`, případně
    `version_info`) se v **major.minor** liší od systémového `python3`.
    Opravná verze (3.14.0 → 3.14.2) venv nezneplatní, protože ji venv
    přežije.
  - `broken`: verze sedí, ale `bin/python -c 'import mail_router'`
    selže.
  - `ok`: jinak.

  Logiku porovnání verzí napiš tak, aby šla otestovat bez roota
  (falešný adresář venvu s `pyvenv.cfg` a falešný `python3` v `PATH`,
  test v `tests/unit/`, vzor `test_deploy.py`).
- **U43 — `install` venv opraví.** `ensure_venv` při `stale` venv smaže
  a vytvoří znovu, s výpisem obou verzí („venv for Python 3.12, system
  python3 is 3.14 — recreating“). Pak následuje `pip_install deps`, jako
  dnes. Při `broken` venv nemaže: `pip_install deps` balíček doinstaluje
  a když to nepomůže, `doctor` to dál hlásí. Mazání jen při `stale` je
  pravidlo, ne heuristika.
- **U44 — `upgrade` venv opraví i bez nových commitů.** Před `git fetch`
  zjisti stav venvu. Při `stale` nebo `broken` patří do plánu krok
  „recreate venv (Python X → Y)“ (jen u `stale`), dále `pip install`
  s dependencies, `schema-migrate` a restart targetu. Platí to i pro
  větev „Already up to date“: tam místo konce proběhne jen tahle oprava
  a `write_revision`. `--dry-run` opravu jen vypíše. Krok musí běžet
  i v `upgrade_after_pull`, protože o krocích rozhoduje nový skript.
- **U45 — `doctor` a `status` řeknou proč.**
  - `doctor` hlásí `stale` jako FAIL s oběma verzemi a radou `sudo
    shpd-mail upgrade` (nebo `install`; vyber jednu a drž ji i ve
    `status` a v chybě `admin()`).
  - Při `broken` zůstává dnešní FAIL `import mail_router`.
  - `status` v hlavičce místo verze ukáže `venv for Python 3.12, system
    3.14 — sudo shpd-mail upgrade`.
  - `admin()` / `admin_root()` při `stale` umřou s toutéž radou, ne
    s obecným „missing or broken“.
- **U46 — dokumentace.**
  - `docs/troubleshooting.md`: nový případ „služby padají s
    `ModuleNotFoundError` po upgradu OS“ (příznak, příčina, oprava jedním
    příkazem; Postfix mezitím poštu odkládá).
  - `docs/operations.md` → upgrade OS: po `do-release-upgrade` pusť
    `sudo shpd-mail upgrade`.

## Mimo rozsah

- Venv připnutý na konkrétní verzi Pythonu (`python3.12` z deadsnakes
  apod.). Router jde vždy se systémovým `python3`.
- Automatická oprava ze systemd (např. `ExecStartPre`). Oprava stojí na
  člověku jedním příkazem, `doctor` a e-mailové alerty ji ohlásí.

## Hotovo když

- [x] Na testovacím serveru: zastaralý venv nasimuluj tak, že
      v `pyvenv.cfg` přepíšeš `version` na `3.12.3` a přejmenuješ
      `lib/python3.14` na `lib/python3.12`, pak restartuj target
      (služby padají).
- [x] `status` a `doctor` hlásí `stale` s oběma verzemi a radou.
- [x] `sudo shpd-mail upgrade --dry-run` bez nových commitů vypíše plán
      opravy a nic nezmění. `sudo shpd-mail upgrade` venv vytvoří znovu,
      doinstaluje balíček, restartuje target a `doctor` je bez FAIL.
      Testovací zpráva do zkušebního DS projde.
- [x] Stejná simulace a `sudo shpd-mail install` venv také opraví (bez
      restartu, jak `install` dělá dnes).
- [x] Simulace `broken` (smazaný `site-packages/mail_router*`
      ve správném venvu): `install` / `upgrade` venv nemažou,
      jen doinstalují.
- [x] `pytest`, `ruff`, `shellcheck` zelené; verze 0.4.1; commit česky
      s `#208`; hlavička `**Stav:**` a `python3 scripts/tasks-index.py`
      ve stejném commitu. **Push jen na pokyn.**
