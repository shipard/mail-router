# Dokumentace — shipard-mail-router

Přečti před implementací to, co se týká tvé práce. Standard, podle
kterého je repozitář uspořádaný: `shipard:docs/services.md`.

| Dokument | Co v něm je |
|---|---|
| [`architecture.md`](architecture.md) | tři procesy, adresy, idempotence, retry a dead letter, durabilita, správa přes `shpd-mail` |
| [`operations.md`](operations.md) | runbook správce: health check, fronta, replay, rotace tokenu, zálohy, logy (`event=…`) |
| [`troubleshooting.md`](troubleshooting.md) | známé chyby (sockety v chrootu Postfixu, sandbox systemd, stohované mounty) |
| [`../deploy/README.md`](../deploy/README.md) | instalace na čistý kontejner, Postfix, TLS, upgrade, převod ze staré instalace |
| [`../tasks/README.md`](../tasks/README.md) | zadání a jejich stav |

## Kontrakty vůči `shpd`

Žijí v hlavním repu, tady se nekopírují:

| Kontrakt | Kde |
|---|---|
| Doručení zprávy `POST /api/v1/_mail/incoming` | `shipard:docs/mail/api-contract.md` |
| Lookup zdrojů dat `GET /_hosting/mail/lookup` | `shipard:docs/hosting.md` §5.3 |
| Report do hostingu `POST /_hosting/mail/report` | `shipard:docs/hosting.md` §5.3a |
| Provoz s hostingem (klíč routeru, lookup-sync) | `shipard:docs/operations/mail-router.md` |
| Doručení do starého Shipardu `POST /papi/mailRouter` (`target: legacy`) | `shipard-old:modules/wkf/core/docs/mail-router.md` |

## Rychlá orientace pro správce

```bash
sudo shpd-mail --help       # standardní a vlastní verby
sudo shpd-mail doctor       # co je špatně a co s tím
sudo shpd-mail status       # verze, git hash, unity, fronta, lookup
```
