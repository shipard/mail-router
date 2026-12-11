# Zastavení workeru nesmí zastavit příjem (#208)

**Stav:** hotovo — ověřeno na Ubuntu 26.04 včetně upgradu ze staré unity

## Co je potřeba udělat

`deploy/systemd/shipard-mail-router.target` má na všechny tři služby
`Requires=` a služby jsou `PartOf=` targetu. `systemctl stop
shipard-mail-router-worker` (nebo restart workeru při ladění) proto zastaví
celý target a s ním policy i receiver — Postfix pak poštu odkládá a příjem
stojí. To popírá důvod tří procesů (`docs/architecture.md` → Tři procesy):
worker se smí zastavit, příjem ne.

- Target: `Requires=` → `Wants=` (start targetu dál spustí všechny tři
  služby; zastavení jedné služby target ani ostatní nezastaví).
- `PartOf=` u služeb zůstává — `systemctl restart|stop` targetu dál ovládá
  všechny tři (`shpd-mail upgrade` restartuje target).
- Ověř, že `shpd-mail status` a `doctor` správně hlásí target aktivní
  a jednu službu zastavenou (dnes by to nenastalo) — zastavená služba
  při běžícím targetu je **FAIL** v `doctor` a viditelná ve `status`.
- `docs/operations.md` → Systemd: zastavení jedné služby (typicky workeru)
  při zachovaném příjmu; `docs/architecture.md` věta o vazbě unit.
- `upgrade` po změně v `deploy/systemd/` unity přeinstaluje — ověř na
  testovacím kontejneru.

## Hotovo když

- [x] Na testovacím kontejneru Ubuntu 26.04 LTS: `systemctl stop
      shipard-mail-router-worker` → policy a receiver běží, testovací zpráva
      se zařadí do fronty (`pending`); `systemctl start …-worker` ji doručí.
- [x] `systemctl restart shipard-mail-router.target` restartuje všechny tři.
- [x] `doctor` hlásí zastavenou službu při běžícím targetu jako FAIL.
- [x] `pytest`, `ruff`, `shellcheck` zelené; commit česky s `#208`;
      hlavička `**Stav:**` a `python3 scripts/tasks-index.py` ve stejném
      commitu. **Push jen na pokyn.**

## Výsledek (2026-12-11)

Oprava vznikla dvakrát souběžně: `3d0bd9c` (jiná session, target
s `Wants=`, `doctor` s dopadem, `operations.md`, `troubleshooting.md`)
a tento task. Sloučeno merge commitem do `stable`; z tohoto tasku
přibylo `status` se zvýrazněnou zastavenou službou, společný popis dopadu
pro `status` i `doctor` (policy → odesílatel dostane 4xx, receiver →
pošta čeká v Postfixu, worker → `pending`), `tests/unit/test_deploy.py`
a věta v `architecture.md`.

Ověřeno na testovacím kontejneru:

- Stará unita (`Requires=`) vrácená do `/etc/systemd/system`: stop workeru
  zastavil target i policy a receiver; `doctor` hlásil rozdíl unity proti
  repu. `shpd-mail upgrade --full` unitu přeinstaloval, `daemon-reload`
  a restart targetu.
- Stop workeru: target, policy a receiver běží, sockety zůstaly, testovací
  zpráva skončila jako `pending`; `status` workera zvýraznil, `doctor` FAIL.
- `systemctl start shipard-mail-router.target` při běžícím targetu
  zastavený worker spustí (`Wants=` se znovu natáhne); zpráva doručena.
- `restart` targetu se zastaveným workerem spustí všechny tři; restart
  při běžících službách restartuje všechny tři; `doctor` pak bez nálezů.

Upgrade z `3d0bd9c` na sloučený `stable` unity nepřeinstaloval —
správně, target byl už stejný.
