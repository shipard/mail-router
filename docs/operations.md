# Operations runbook

Praktický průvodce pro administrátora. Předpokládá, že router běží podle
`deploy/README.md`. Všechno jde přes `sudo shpd-mail <verb>` — CLI se
pod uživatele služby přepíná samo; přehled verbů `shpd-mail --help`.

## Co udělat každé ráno (health check)

```bash
sudo shpd-mail status     # verze, git hash, unity, fronta, lookup
sudo shpd-mail doctor     # celé prostředí: OK / WARN / FAIL, exit 1 jen při FAIL
```

`status` vypíše mimo jiné:

```
Queue:
  pending 0, in_flight 0 (stale > 1 min: 0), delivered 12453, dead_letter 0
  oldest pending: -
```

- `pending` — malé číslo, roste a klesá; `oldest pending` v minutách
  znamená, že worker nestíhá nebo shpd neodpovídá.
- `in_flight` — téměř vždy 0; `stale > 1 min` > 0 = zablokovaný worker
  (viz níže). Fronta nemá čas převzetí, počítá se od chvíle, kdy byla
  zpráva na řadě — je to horní odhad.
- `dead_letter` — ideálně 0; > 0 vyžaduje pozornost.

Když `dead_letter > 0`, přečti si, co v DLQ uvízlo:

```bash
sudo shpd-mail dlq
```

`doctor` vrací 1 jen při skutečném problému, varování exit kód neshodí —
hodí se do monitoringu.

Reálné scénáře a řešení jsou níže v sekci [Dead-letter replay](#dead-letter-replay).

## Upgrade

```bash
sudo shpd-mail upgrade --dry-run   # příchozí commity a plán, nic nemění
sudo shpd-mail upgrade             # pull a jen ty kroky, které diff potřebuje
```

Restartuje jen při změně kódu, závislostí nebo unit; mountů nesahá.
Podrobně `deploy/README.md` → Upgrade.

## Systemd management

Router se ovládá přes `shipard-mail-router.target`, který sdružuje všechny tři
služby (policy, receiver, worker). Target samotný běh nespouští — jen reprezentuje
celou skupinu.

```bash
# Vše najednou
systemctl start    shipard-mail-router.target
systemctl stop     shipard-mail-router.target
systemctl restart  shipard-mail-router.target

# Jednotlivě (když chceš oprášit jen worker kvůli hotfixu)
systemctl restart  shipard-mail-router-worker

# Enable at boot
systemctl enable   shipard-mail-router.target

# Disable (pauza router, Postfix bude kupit mail v queue)
systemctl disable  shipard-mail-router.target
```

**Pořadí při potížích:** nikdy nerestartuj **receiver bez pozornosti k running LMTP**
— Postfix čeká na 250 OK. Pokud receiver zabiješ v půlce přenosu, Postfix retryuje
za pár minut, není to problém, jen to generuje warning v mail logu.

## Inspekce queue

```bash
sudo shpd-mail stats              # počty, nejstarší čekající, zaseknuté in_flight
sudo shpd-mail stats --json       # totéž strojově
sudo shpd-mail dlq --limit 50     # posledních 50 dead-letter položek
```

Doručené zprávy starší než `queue.prune_delivered_days` (výchozí 7) maže
jednou denně `shipard-mail-router-prune.timer`. Stav timeru ukáže
`shpd-mail status`, výsledek běhu `shpd-mail logs` (event `queue_pruned`).

Přímo SQLite pro ad-hoc dotazy:

```bash
sudo -u shipard-mail-router sqlite3 /var/lib/shipard-mail-router/queue.db

sqlite> SELECT state, COUNT(*) FROM queue GROUP BY state;
sqlite> SELECT id, ds_id, recipient_email, dead_letter_reason
        FROM queue WHERE state='dead_letter' ORDER BY id DESC LIMIT 20;
sqlite> SELECT id, ds_id, recipient_email, attempt_count, last_error
        FROM queue WHERE state='pending' AND attempt_count > 0;
```

### Význam stavů

| Stav          | Co znamená                                                                 |
|---------------|----------------------------------------------------------------------------|
| `pending`     | Čeká na workera. Přirozeně se pohybuje `pending → in_flight → delivered`. |
| `in_flight`   | Worker právě volá shpd API. Obvykle jen desítky ms. Dlouhodobě > 1 min = zablokovaný worker (viz níže). |
| `delivered`   | Úspěšně zpracované shpd. Drží se `queue.prune_delivered_days` (7 dní) kvůli debugu, pak denní prune. |
| `dead_letter` | 4 neúspěchy, nebo permanentní 4xx. Vyžaduje manuální zásah.                |

**`in_flight` zasekne-li se** (`stale > 1 min` ve `stats`): nejčastěji kvůli
restartu workera uprostřed HTTP requestu. Worker při startu `in_flight` vrací
do `pending` sám, takže první krok je `sudo systemctl restart
shipard-mail-router-worker`. Ruční reset (verb přijde v etapě 2, #208 D3):

```sql
UPDATE queue SET state='pending'
WHERE state='in_flight' AND id IN (SELECT id FROM queue WHERE state='in_flight');
```

## Dead-letter replay

DLQ nemá automatickou retry logiku (záměrně — 4xx bývají permanentní). Když je v
DLQ mail, který tam neměl být (třeba 500 kvůli dočasné shpd chybě, kterou jsi
mezitím opravil), vrať ho do fronty takto.

> Replay zatím nemá verb — ruční SQL níže zůstává, dokud nepřijde
> `shpd-mail queue retry` (etapa 2, #208 D3).

```bash
# 1. Zjisti id a důvod
sudo shpd-mail dlq

# 2.–3. SQL nad frontou (jako uživatel služby):
sudo -u shipard-mail-router sqlite3 /var/lib/shipard-mail-router/queue.db
```

```sql
-- 2. Ověř, že je to ta správná položka
SELECT id, ds_id, recipient_email, dead_letter_reason, attempt_count
FROM queue WHERE id=123;

-- 3. Vrať do fronty
UPDATE queue SET state='pending',
                 attempt_count=0,
                 next_attempt_at=NULL,
                 dead_letter_reason=NULL,
                 last_error=NULL
WHERE id=123;
```

Worker ji zpracuje při dalším tick (5 s default).

**Bulk replay** (např. všechny z jednoho DS po jeho downtime):

```sql
UPDATE queue SET state='pending', attempt_count=0,
                 next_attempt_at=NULL, dead_letter_reason=NULL, last_error=NULL
WHERE state='dead_letter' AND ds_id='firma-xyz';
```

**Varování:** Když důvod DLQ byl 422 VALIDATION_ERROR kvůli trvale chybnému
obsahu mailu (např. neexistující mailbox, malformed MIME), replay skončí
okamžitě zase v DLQ. Nejdřív oprav příčinu na shpd straně (např. doplň
mailbox, nebo `bin/shpd-ds mail-router-bootstrap`).

## Rotace API tokenu

**Router napojený na hosting (lookup-sync):** rotaci udělej na hostingu —
`shpd-ds mail-router-setup --force --json` na DS a nový token vlož do
evidence hostingu (admin form, pole Mail token); do 2 minut ho stáhne
timer. Ruční edit `lookup.json` by další sync přepsal.

**Ručně spravovaný router:**

1. **Na shpd straně:** `bin/shpd-ds mail-router-setup --force` — vygeneruje nový
   `shpd_ak_...` token. Starý **zůstane platný**, dokud ho nerevokneš.
2. Edituj `/etc/shipard-mail-router/lookup.json` — nahraď `api_token`.
3. Změna se načte při dalším requestu (mtime watch). Netřeba restart routeru.
4. Ověř: `sudo shpd-mail lookup show firma-xyz@shipard.email` (token jen
   prefixem — musí sedět s novým), pak `sudo shpd-mail logs -f` + pošli
   testovací mail.
   Úspěšné doručení = nový token funguje.
5. **Až teď** revokni starý token na shpd straně.

Kdyby krok 4 selhal (401 v logu), nerevokuj starý token a zjisti, proč nový
nefunguje (překlep, chybný scope, atd.).

## Přidání / přejmenování DS

Lookup tabulka podporuje více klíčů pro jeden DS. Při přidání:

```json
"data_sources": {
  "4l3j-z0bz-kz39-echj": { "api_url": "...", "api_token": "..." },
  "firma-xyz":           { "api_url": "...", "api_token": "..." }
}
```

Oba klíče směřují na stejný DS — router nerozlišuje. Pro přejmenování stačí
přidat nový klíč a nechat starý ještě chvíli aktivní, po přechodu odstranit.

Změny se načtou automaticky (mtime watch), bez restartu. Kontrola obsahu
a směrování:

```bash
sudo shpd-mail config-check
sudo shpd-mail lookup show firma-xyz@shipard.email
```

**Router napojený na hosting (lookup-sync):** nové DS přibývají samy —
hosting servíruje všechny aktivní DS s mail tokenem (ds_id i web-id
slug). Ruční zásahy do `lookup.json` další sync přepíše.

## Kapacita a limity

**Disk — sleduj:**

```bash
df -h /var/lib/shipard-mail-router    # queue.db + WAL
df -h /run                            # sockety, zanedbatelné
df -h /var/log                        # journald
```

Růst `queue.db` by měl být lineární — ~10 KB per mail × deliver + 7 dní = cca
70 KB/mail. 100 000 mailů/měsíc → ~7 GB. Prune snižuje na ~5 % objemu.

**Queue size alerty:** `alerts.queue_size_threshold` v `config.yaml` (default 100).
Když `pending > 100`, pošle se mail admin-adresám. Throttle 30 min.

**Message size limit:** 25 MB (Postfix, `message_size_limit = 26214400`). Mail
větší → Postfix ho odmítne v SMTP.

**Počet příloh:** bez limitu, ale warning v logu při > 50. Praktický limit dá
shpd při uploadu.

## Přidání dalšího workera (škálování)

Default je 1 worker. SQLite `BEGIN IMMEDIATE` v `dequeue_batch` zabrání
double-fetch. Přidání N-tého workera:

```bash
# /etc/systemd/system/shipard-mail-router-worker-2.service
# (zkopíruj shipard-mail-router-worker.service a přejmenuj)

systemctl daemon-reload
systemctl enable --now shipard-mail-router-worker-2
```

Ověř, že oba zpracovávají:

```bash
sudo shpd-mail logs -f
```

Takový unit není v `deploy/systemd/`, `doctor` ho nekontroluje a `upgrade`
ho nerestartuje přes target, pokud nemá `PartOf=shipard-mail-router.target`.

Doporučená hranice pro uvažování o druhém workeru: trvalý `pending > 50`.

## Backup a restore

### Backup

Před major ops (upgrade, velká úprava queue):

```bash
sudo -u shipard-mail-router sqlite3 /var/lib/shipard-mail-router/queue.db \
    ".backup /tmp/queue-backup-$(date +%F).db"

# Konfigurace:
cp -a /etc/shipard-mail-router /tmp/shipard-mail-router-config-$(date +%F)
```

### Restore

```bash
systemctl stop shipard-mail-router.target
cp /tmp/queue-backup-YYYY-MM-DD.db /var/lib/shipard-mail-router/queue.db
chown shipard-mail-router:shipard-mail-router /var/lib/shipard-mail-router/queue.db
systemctl start shipard-mail-router.target
```

**Pozor:** SQLite má WAL soubory `queue.db-wal` a `queue.db-shm` vedle
hlavního souboru. Backup pomocí `.backup` je konzistentní, plain `cp` není.

## Logy

Všechny služby logují do journaldu jako JSON, jeden záznam na řádek:

```bash
sudo shpd-mail logs -f              # všechny unity shipard-mail-router*
sudo shpd-mail logs -n 500          # posledních 500 řádků
sudo shpd-mail logs -f --postfix    # + Postfix (postfix@-.service)

# jedna služba nebo časové okno — přímo journalctl:
journalctl -u shipard-mail-router-worker --since "1 hour ago"
```

Klíčové eventy (hledej `msg=...`):

| Event              | Význam                                                      |
|--------------------|-------------------------------------------------------------|
| `mail_enqueued`    | Přijato LMTP, zapsáno do queue.                             |
| `mail_duplicate`   | Přišlo znovu, idempotency zabránilo duplikátu.              |
| `processing`       | Worker začal zpracovávat.                                   |
| `delivered`        | Úspěch — shpd vrátil 201.                                   |
| `retry_scheduled`  | shpd 5xx, zařadí se za N minut zpět.                        |
| `dead_letter`      | Překročen max_attempts nebo 4xx.                            |
| `policy_verdict`   | Verdikt pro každý RCPT (DEBUG level).                       |
| `lookup_loaded`    | Lookup reload po změně `lookup.json`.                       |
| `lookup_invalid`   | `lookup.json` neprošel validací — reload odmítnut, policy odpovídá DEFER (Postfix zkusí znovu); `shpd-mail config-check` ukáže proč. |
| `alert_sent`       | Alert mail odeslán adminovi.                                |
| `lookup_sync_unchanged` | lookup-sync: hosting vrátil 304, soubor beze změny.    |
| `lookup_sync_updated`   | lookup-sync: nový obsah atomicky zapsán.               |
| `lookup_sync_failed`    | lookup-sync: síť/HTTP/validace selhala — jede se na stale lookup. |
| `lookup_sync_empty_data_sources` | lookup-sync: hosting poslal prázdný seznam DS (zapsáno, ale podezřelé). |
| `queue_pruned`     | Denní úklid smazal `deleted` doručených zpráv starších než `days`. |

**Zdravý log při provozu** vypadá jako: `lookup_loaded` (při startu), pak stream
`policy_verdict`, `mail_enqueued`, `processing`, `delivered`. Nic varovného.

**Nezdravý log:** opakovaný `retry_scheduled` na stejném id, `dead_letter`,
`alert_sent`, nebo `WARNING`/`ERROR` level.

## Chaos testing checklist (před produkcí)

Před tím, než pustíš na router externí maily, projdi tyto scénáře:

- [ ] **shpd down během doručení** — `systemctl stop shpd` na shpd straně,
      pošli mail, zkontroluj, že jde do `pending` s rostoucím `attempt_count`.
      Po `systemctl start shpd` se během 1–30 min doručí.
- [ ] **Worker restart uprostřed** — pošli mail, rychle `systemctl restart worker`.
      Mail buď ještě nebyl odeslán (zůstane `pending`) nebo byl odeslán a shpd
      ho díky idempotency klíči nezduplikuje.
- [ ] **Neplatný token** — dočasně zneplatni token v shpd, pošli mail, nech
      worker 4× retrynout → DLQ → e-mail alert dorazí.
- [ ] **25 MB attachment** — pošli velký mail, zkontroluj že projde plnou pipeline.
- [ ] **Mail bez Message-ID** — pošli raw přes netcat bez Message-ID, zkontroluj,
      že projde (idempotency se jen neaplikuje).
- [ ] **Policy reject** — mail na neznámé DS → `550` během SMTP, neenqueue.
- [ ] **Prune** — ručně posuň `delivered_at` o 10 dní zpátky, spusť
      `sudo systemctl start shipard-mail-router-prune.service`, ověř cleanup
      (`queue_pruned` v `shpd-mail logs`).

## Deinstalace (pro potřeby čisté re-instalace)

```bash
# 1. Zastavit a disable services a timery
systemctl disable --now shipard-mail-router.target \
    shipard-mail-router-lookup-sync.timer shipard-mail-router-prune.timer

# 2. Postfix back to default (otevři main.cf, odstraň blok shipard-mail-router)
systemctl reload postfix

# 3. Backup queue, kdyby něco:
cp /var/lib/shipard-mail-router/queue.db /tmp/queue-$(date +%F).db

# 4. Odmontovat bind mount (pokud existuje)
umount /var/spool/postfix/var/run/shipard-mail-router 2>/dev/null
sed -i '/shipard-mail-router/d' /etc/fstab

# 5. Smazat
rm -rf /opt/shipard-mail-router
rm -rf /etc/shipard-mail-router
rm -rf /var/lib/shipard-mail-router
rm -f  /etc/systemd/system/shipard-mail-router-*.service
rm -f  /etc/systemd/system/shipard-mail-router-*.timer
rm -f  /etc/systemd/system/shipard-mail-router.target
rm -f  /usr/bin/shpd-mail
systemctl daemon-reload

# 6. Uživatel (opce)
userdel shipard-mail-router
```

Po tomhle jde bootstrap z `README.md` (`git clone` + `shpd-mail install`)
pustit znovu na zelené louce.
