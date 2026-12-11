# Zastavení workeru nesmí zastavit příjem (#208)

**Stav:** naplánováno — nález z ověření etapy 2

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

- [ ] Na testovacím kontejneru Ubuntu 26.04 LTS: `systemctl stop
      shipard-mail-router-worker` → policy a receiver běží, testovací zpráva
      se zařadí do fronty (`pending`); `systemctl start …-worker` ji doručí.
- [ ] `systemctl restart shipard-mail-router.target` restartuje všechny tři.
- [ ] `doctor` hlásí zastavenou službu při běžícím targetu jako FAIL.
- [ ] `pytest`, `ruff`, `shellcheck` zelené; commit česky s `#208`;
      hlavička `**Stav:**` a `python3 scripts/tasks-index.py` ve stejném
      commitu. **Push jen na pokyn.**
