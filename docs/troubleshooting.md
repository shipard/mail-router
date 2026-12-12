# Troubleshooting

Praktický seznam problémů, na které se narazilo — seřazeno podle frekvence
(nejčastější nahoře).

**Začni vždy** `sudo shpd-mail doctor` — zkontroluje uživatele a práva,
balíčky, venv, config a lookup, unity, bind mount, skupinu `postfix`,
`main.cf`, služby antispamu, konfiguraci rspamd, certifikát, DNS, sockety
a dosažitelnost hostingu a u každé chyby řekne, co dál. Logy: `sudo shpd-mail logs -f` (`--postfix` přidá Postfix).

## `No such file or directory` u LMTP socketu (Postfix chroot)

**Symptom:** Mail log Postfixu ukazuje:

```
status=deferred (connect to ns-mail[/var/run/shipard-mail-router/lmtp.sock]:
 No such file or directory)
```

Socket přitom existuje — `ls -la /run/shipard-mail-router/` ho ukazuje.

**Příčina:** Postfix běží chrootovaně pod `/var/spool/postfix/`. Z jeho
perspektivy cesta `/run/shipard-mail-router/lmtp.sock` neexistuje, protože
chroot ji mapuje na `/var/spool/postfix/run/shipard-mail-router/lmtp.sock`,
která není.

**Fix:** bind mount router runtime dir do chrootu. Záznam ve `fstab`
a adresář v chrootu zařídí `sudo shpd-mail install`; připojit jen tuhle
jednu cestu (nikdy `mount -a`, viz stohované mounty níže):

```bash
mountpoint -q /var/spool/postfix/var/run/shipard-mail-router \
    || sudo mount /var/spool/postfix/var/run/shipard-mail-router

# Ověř:
ls /var/spool/postfix/var/run/shipard-mail-router/
# expect: lmtp.sock  policy.sock
```

Pokud `mount` selže s "source does not exist", router ještě neběží —
nejdřív `systemctl start shipard-mail-router.target`, pak `mount`.

### Varianta: sockety zmizely po zastavení workera

**Symptom (potkáno 2026-12-11 na kontejneru, #208):** po
`systemctl stop shipard-mail-router-worker` je neaktivní i target, policy
a receiver, v `/run/shipard-mail-router/` nejsou sockety a Postfix
odkládá poštu s `lmtp.sock: No such file or directory`.

**Příčina:** unity před verzí s opravou měly v targetu `Requires=` na
všechny tři služby. Zastavení jedné služby zastavilo target a ten přes
`PartOf=` zbylé dvě.

**Fix:** `sudo shpd-mail upgrade` (nebo `--full`) nahraje target
s `Wants=`; potom `sudo systemctl start shipard-mail-router.target`.
Od té doby stop, restart i pád jedné služby ostatní nezastaví
(`docs/operations.md` → Systemd management).

## Services selhávají s `Read-only file system`

**Symptom:** `journalctl` ukazuje:

```
OSError: [Errno 30] Read-only file system: '/var/run/shipard-mail-router/lmtp.sock'
```

**Příčina:** Systemd sandbox (`ProtectSystem=strict`) nerespektuje
`/var/run/X` v `ReadWritePaths`, protože `/var/run` je symlink na `/run`.
Při sandbox aplikaci se resolve cesta liší — whitelist neplatí.

**Fix:** v systemd units používat kanonickou cestu `/run/shipard-mail-router`
místo `/var/run/...`. V repu aktuální verze toto používá; pokud máš starou
verzi, `sudo shpd-mail upgrade --full` unity přepíše z repa.

```ini
# Správně:
ReadWritePaths=/var/lib/shipard-mail-router /run/shipard-mail-router
```

Pokud nepomůže ani tohle, diagnostika přes vypnutí sandboxu:

```bash
systemctl edit shipard-mail-router-receiver
# [Service]
# ProtectSystem=

systemctl daemon-reload
systemctl restart shipard-mail-router-receiver
```

Pokud teď najede, máš jistotu, že problém je v sandboxu. V LXC container je
`ProtectSystem=strict` často sporné — izolace je už na úrovni kontejneru.

### Varianta: unity správně, restart nepomáhá, až reboot ano

**Symptom (reálně potkáno 2026-08):** stejné `EROFS` na kanonické cestě
`/run/shipard-mail-router/lmtp.sock`, `diff` nasazených unit proti repu
čistý (`RuntimeDirectory` i `ReadWritePaths` v pořádku), `daemon-reload`
+ restart služeb nepomůže — pomůže až reboot stroje.

**Příčina (potvrzeno 2026-12-11 na čistém kontejneru, #208):** všechny tři
služby sdílejí `RuntimeDirectory=shipard-mail-router` a systemd ten adresář
bez `RuntimeDirectoryPreserve=` **smaže při každém zastavení služby** —
stačí `systemctl restart shipard-mail-router.target` nebo restart jedné
služby. Bind mount v chrootu Postfixu pak drží smazaný adresář
(`findmnt` ukáže zdroj `tmpfs[/shipard-mail-router//deleted]`), nové
spuštění služeb ve svém sandboxu narazí na `Read-only file system`
a skončí v restart smyčce. Opakované `mount -a` přidává stožené mounty
navrch.

Od verze 0.2.0 mají unity `RuntimeDirectoryPreserve=yes`: adresář
zastavení služeb přežije (zmizí až rebootem) a mount zůstává platný.
`shpd-mail doctor` mount na smazaný adresář hlásí jako FAIL.

**Diagnostika:**

```bash
sudo shpd-mail doctor
findmnt -R /run/shipard-mail-router
findmnt -R /var/spool/postfix/var/run/shipard-mail-router
# podezřelé: zdroj s //deleted, víc než jeden záznam na téže cestě
# (stožené mounty), nebo ro/ properties
```

**Fix bez rebootu:**

```bash
sudo systemctl stop shipard-mail-router.target shipard-mail-router-policy \
    shipard-mail-router-receiver shipard-mail-router-worker
while mountpoint -q /var/spool/postfix/var/run/shipard-mail-router; do
    sudo umount /var/spool/postfix/var/run/shipard-mail-router
done
sudo systemctl start shipard-mail-router.target
sudo mount /var/spool/postfix/var/run/shipard-mail-router
sudo shpd-mail doctor
```

Starší unity bez `RuntimeDirectoryPreserve=` opraví
`sudo shpd-mail upgrade` (nebo `--full`): unity se nahrají a
`daemon-reload` proběhne před restartem, takže adresář přežije už ten.

**Prevence:** nespouštět `mount -a` přes běžící služby. `shpd-mail install`
připojuje jen jednu cestu a jen když připojená není (`mountpoint -q`),
`shpd-mail upgrade` mountů nesahá vůbec.

## Bind mount nevzniká po instalaci

**Symptom:** Po `shpd-mail install` není bind mount aktivní (`doctor`:
„bind mount … is not active“), a/nebo `mount` hlásí, že zdroj neexistuje.

**Příčina:** Router ještě nebyl spuštěn, `RuntimeDirectory=` v systemd unit
adresář `/run/shipard-mail-router/` ještě nevytvořila.

**Fix:**

```bash
sudo systemctl start shipard-mail-router.target
ls /run/shipard-mail-router/    # musí existovat
sudo mount /var/spool/postfix/var/run/shipard-mail-router
ls /var/spool/postfix/var/run/shipard-mail-router/    # musí obsahovat sockety
sudo systemctl restart postfix
```

Pořadí: router → mount → postfix.

## Policy socket není čitelný pro Postfix

**Symptom:** Postfix log: `warning: connect to private/policy: Permission denied`.

**Fix:** `sudo shpd-mail install` (přidá `postfix` do skupiny, idempotentně),
pak `sudo systemctl restart postfix`.

Sockety jsou vytvářené s módem 0660 a skupinou `shipard-mail-router`. Postfix
musí být v té skupině. Členství se aplikuje až při **restartu** postfixu (ne
reloadu).

## `Relay access denied` pro shipard.email

**Symptom:** externí mail vrací 550, journal Postfixu ukazuje:

```
NOQUEUE: reject: RCPT from ...: 554 5.7.1 <...>: Relay access denied
```

**Příčina:** doména z lookupu chybí ve `virtual_mailbox_domains` v main.cf.
Bez toho Postfix nepovažuje doménu za lokální a shodí mail jako relay.
Typicky po nové doméně v lookupu z hostingu (`postfix_domains_out_of_sync`
v `shpd-mail logs`).

**Fix:** `sudo shpd-mail postfix check` ukáže rozdíl,
`sudo shpd-mail postfix apply` ho nastaví a reloadne Postfix.

## Policy server vrací DEFER pro všechno

**Symptom:** `journalctl -u shipard-mail-router-policy` logs `policy_handler_error`.

**Příčiny:**

1. `lookup.json` není čitelný procesem `shipard-mail-router`. Zkontroluj
   `ls -la /etc/shipard-mail-router/lookup.json` a vlastnictví.
2. JSON je syntakticky chybný nebo neprošel validací (chybí `hosts`,
   `data_sources`, `api_url`, `api_token`) — v logu `lookup_invalid`.
   Přesný důvod:
   ```bash
   sudo shpd-mail config-check
   ```

## `451 4.3.0 Temporary failure` od LMTP receiveru

**Symptom:** Postfix log:

```
status=deferred (host ... said: 451 4.3.0 Temporary failure)
```

**Příčina:** Enqueue do SQLite selhal. Typicky:

- **Disk plný** — `df -h /var/lib/shipard-mail-router`.
- **Oprávnění k queue.db** — `ls -la /var/lib/shipard-mail-router/queue.db`.
- **queue.db corrupted** — rzký restart systému během zápisu. `sqlite3 queue.db "PRAGMA integrity_check;"`.
- Mail > 25 MB — Postfix by měl odfiltrovat dřív, ale pokud to projde, zkontroluj
  `message_size_limit` v Postfixu.

## Mail přijat, ale worker nic nedělá

1. `sudo shpd-mail status` — běží worker? je v queue `pending`? Target
   může být `active` i se zastaveným workerem (`Wants=`), rozhoduje řádek
   `shipard-mail-router-worker.service`.
2. `journalctl -u shipard-mail-router-worker -n 50`
3. `sudo shpd-mail stats` — jak stará je nejstarší čekající zpráva?
4. Má DS v lookup.json platnou `api_url`? `sudo shpd-mail lookup show <adresa>`
5. Ověř, že je endpoint dostupný z routeru:
   ```bash
   curl -I https://api-url.example.com/api/v1/_mail/incoming
   ```

## HTTP 404 → DLQ (`Not found`)

**Příčina:** `api_url` v `lookup.json` neobsahuje správný base URL, nebo má
dvojitý path segment. Router automaticky přidává `/api/v1/_mail/incoming`,
takže `api_url` má být **bez tohoto suffixu**.

**Správně:**

```json
"api_url": "https://shpd-server.example.com"
```

nebo v IP-based dev módu:

```json
"api_url": "http://10.0.0.5/a3f2-b8c1-d4e7-f9a0"
```

Šipka ke shpd routeru určuje DS ID buď z domény (`domains.json`) nebo z
prvního path segmentu (dev mode s IP adresou).

## HTTP 401 → DLQ

Token v `lookup.json` je neplatný/expirovaný/revoknutý. Viz
`operations.md#rotace-api-tokenu`.

## HTTP 422 → DLQ

Server zamítl validaci. Typické důvody:

- `sender_email` neprošel validací (mail s prázdným `From:`, nebo RFC-invalid
  adresou).
- `mailbox` neexistuje — admin ho smazal, nebo DS nemá žádnou
  `is_default=1`. Na shpd straně: `bin/shpd-ds mail-router-bootstrap`.

Detailní důvod: `sudo shpd-mail dlq`.

## HTTP 500 × 4 → DLQ

shpd opakovaně selhává. Problém je na shpd straně, ne v routeru.

1. Zkontroluj shpd logy (PHP-FPM error log, nginx error log).
2. Po opravě dej mail z DLQ manuálně zpět do `pending` — viz
   `operations.md#dead-letter-replay`.

## Starý Shipard vrací 401 nebo 404

Platí pro záznamy `"target": "legacy"` (kontrakt
`shipard-old:modules/wkf/core/docs/mail-router.md`). `trace` i `queue
show` u pokusu ukážou `→ legacy`, důvod je v `sudo shpd-mail dlq`.

**401 `unauthorized` → DLQ.** Poštovní klíč v `lookup.json` nesedí s tím,
který drží zdroj dat:

- klíč se mezitím přegeneroval (`shpd-app mail-router-key --rotate`
  zneplatní předchozí),
- zdroj dat klíč nemá vůbec, nebo je jeho `config/mailRouter.json`
  poškozený — `shpd-app mail-router-key --status` v adresáři zdroje dat,
- v `lookup.json` je klíč jiného zdroje dat nebo překlep
  (`sudo shpd-mail lookup show <adresa>` ukáže prefix `shpd_mr_…`).

Oprava: nový klíč (`shpd-app mail-router-key --rotate`) do `api_token`,
pak `sudo shpd-mail queue retry <id>` (nebo `--ds <id>`). Stejná položka
fronty nese stejný `X-Idempotency-Key`, takže zpráva, která už jednou
prošla, se nezaloží podruhé.

**404 → DLQ.** Vstup starého Shipardu sám 404 nevrací — neznámá schránka
tam není chyba. 404 znamená, že `api_url` nevede na zdroj dat: chybí nebo
přebývá path segment, překlep v adrese, nebo starý Shipard ještě vstup
`papi/mailRouter` nemá (modul `wkf.core` bez upgradu). `api_url` je adresa
zdroje dat **bez** `/papi/mailRouter` — router ho přidá:

```bash
# 401 = adresa i vstup existují (chybí klíč), 404 = špatná adresa
curl -s -o /dev/null -w '%{http_code}\n' -X POST '<api_url>/papi/mailRouter'
```

Další kódy starého Shipardu: **400** `bad_request` (chybí
`X-Idempotency-Key` nebo prázdné tělo — chyba routeru, nahlas ji),
**413** `too_large` (zpráva nad `post_max_size` serveru),
**422** `unparseable` (ve zprávě není žádná hlavička), **5xx** — router
opakuje jako u Nového Shipardu.

## Služby padají s `ModuleNotFoundError` po upgradu OS

**Příznak:** po `do-release-upgrade` (např. Ubuntu 24.04 → 26.04) padají
všechny tři služby dokola s `ModuleNotFoundError: No module named
'mail_router'`. `status` a `doctor` hlásí `venv for Python 3.12, system
python3 is 3.14`.

**Příčina:** upgrade OS vyměnil systémový Python. `venv/bin/python` je
symlink na `/usr/bin/python3`, takže existuje dál a spouští novou verzi,
ale balíčky leží v `lib/python3.12/site-packages`, kam nová verze nevidí.

**Pošta se neztrácí:** policy ani LMTP neodpovídají, Postfix proto
odesílatelům vrací dočasnou chybu (4xx) a ti to zkoušejí znovu. Po opravě
pošta dorazí sama.

**Fix:** jeden příkaz, který venv smaže, vytvoří znovu pro nový Python,
nainstaluje balíček, spustí migraci schématu a restartuje target. Funguje
i bez nových commitů:

```bash
sudo shpd-mail upgrade --dry-run   # plán: recreate venv (Python 3.12 → 3.14), …
sudo shpd-mail upgrade
sudo shpd-mail doctor
```

Venv nenese žádná data (config, lookup a fronta jsou jinde), smazat ho je
bezpečné. `sudo shpd-mail install` venv opraví taky, jen target
nerestartuje. Venv, kterému chybí balíček, ale verze Pythonu sedí
(`'import mail_router' fails`), se nemaže, jen se do něj balíček
doinstaluje.

## Worker restart loop

Typicky chyba v `config.yaml`. Služba při startu config validuje a při
chybě skončí s exit 1 a seznamem chyb s cestou klíče v journalu. Totéž
bez restartů:

```bash
sudo shpd-mail config-check
```

Padají-li všechny tři služby s `ModuleNotFoundError`, je to venv po
upgradu OS — viz [výše](#služby-padají-s-modulenotfounderror-po-upgradu-os).

## Lookup.json se nereloaduje

**Symptom:** Změnil jsi `lookup.json`, ale router pořád používá starou hodnotu.

**Příčiny:**

- `lookup_reload: false` v `config.yaml`.
- Soubor byl přepsán `sed -i` nebo editorem, který vytvoří nový inode — mtime
  watch mtime vidí, ale některé editory zachovávají mtime. Ověř mtime:
  ```bash
  stat /etc/shipard-mail-router/lookup.json
  ```
- Chybný JSON nebo obsah — reload se odmítne (log `lookup_invalid`)
  a policy do opravy odpovídá DEFER. Důvod: `sudo shpd-mail config-check`.

Workaround: po změně `lookup.json` udělej `systemctl restart shipard-mail-router.target`.

## Lookup-sync nestahuje z hostingu

**Symptom:** Nový DS na hostingu se v `lookup.json` neobjevuje.

**Diagnostika:**

```bash
sudo shpd-mail status        # timer, poslední běh a výsledek, ETag, čas změny lookupu
sudo shpd-mail lookup-sync   # ruční běh přes systemd + výpis z journalu
sudo shpd-mail doctor        # řádek „lookup-sync URL: HTTP …“ (jen GET, nic nezapíše)
```

**Příčiny podle logu:**

- `lookup_sync_not_configured` / hláška o chybějící sekci — doplň
  `lookup_sync:` (url, api_key) do `config.yaml`.
- `lookup_sync_failed` s `status: 401` — klíč routeru je špatný nebo
  revokovaný; na hostingu `shpd-ds hosting-router-key --generate`.
- `lookup_sync_failed` s `reason: http_error/timeout` — hosting je
  nedostupný; router jede na stale lookup, pošta se neztrácí.
- `lookup_sync_failed` s `reason: invalid_payload` — hosting poslal
  nevaliditelný obsah; soubor zůstal nedotčený, nahlaš to správci hostingu.
- `lookup_sync_unchanged` a DS pořád chybí — DS na hostingu nemá vyplněný
  mail token nebo není `active`; zkontroluj řádek DS v evidenci hostingu.

## Hosting hlásí „router mlčí“ (`router_silent`)

**Symptom:** v hostingu nález `hosting.core.router_silent` — poslední
report routeru je starší než 15 minut. Jiné nálezy routeru (`router_service_down`,
`router_dead_letter`, …) hodnotí poslední doručený snímek, takže můžou
být zastaralé.

**Diagnostika na routeru:**

```bash
sudo shpd-mail status        # řádek report.timer a „report last run: … (výsledek)“
sudo shpd-mail report        # jeden běh teď + výpis z journalu
sudo shpd-mail doctor        # report: timer zapnutý, poslední běh OK
```

**Příčiny:**

- `Report to hosting: off` ve `status` — chybí sekce `report:` v
  `config.yaml`; [zapnutí](operations.md#report-do-hostingu).
- timer `inactive` / `disabled` — `sudo systemctl enable --now
  shipard-mail-router-report.timer` (`install` ani `upgrade` ho nezapínají).
- `report_rejected` s `status: 401` — klíč routeru je špatný nebo
  revokovaný (třeba nový `hosting-router-key --generate` pro lookup-sync
  zneplatnil starý). Nový klíč vlož do `report.api_key` i
  `lookup_sync.api_key`.
- `report_rejected` s `status: 422` — hosting report odmítl, `details`
  nesou cesty nálezů; obvykle router novější než hosting (nový `format`)
  nebo naopak. Nahlaš správci hostingu.
- `report_rejected` s `status: 413` — tělo přes 256 KB (`bytes` v logu);
  velmi mnoho aktivních DS za týden.
- `report_failed` s `reason: http_error/timeout`, nebo 5xx — hosting je
  nedostupný; router jede dál, report se zkusí za 5 minut. Dostupnost
  z routeru: `curl -sS -o /dev/null -w '%{http_code}\n' -X POST <report.url>`
  (bez klíče čekej 401).
- `report_failed` s `reason: endpoint_missing` (404) — hosting ještě nemá
  endpoint reportu; upgrade shpd na hostingu.
- `report_build_failed` — report nešel sestavit z databází (`err`);
  `sudo shpd-mail doctor` ukáže schéma a cesty.
- Router hlásí `report_sent`, hosting přesto mlčí — URL míří na jiný
  hosting (DS) nebo klíč patří jinému řádku routeru.

## Deník se nezapisuje (`journal_write_failed`)

**Symptom:** v `shpd-mail logs` event `journal_write_failed` s `dropped`
a `err`; `shpd-mail trace` nevidí verdikty policy (jen řádky fronty bez
verdiktu, „no policy verdict in the journal“). **Pošta tím netrpí** —
verdikt se počítá a posílá dřív, než se na deník vůbec sáhne.

**Příčiny podle `err`:**

- `unable to open database file`, `readonly database` — `journal.db` nebo
  jeho adresář nemá zápis pro `shipard-mail-router`
  (`ls -la /var/lib/shipard-mail-router/`). `journal.db` mimo
  `/var/lib/shipard-mail-router` (volba `journal.db`) unit policy nepustí
  (`ReadWritePaths`) — nech výchozí cestu.
- `database is locked` — něco drží zápisový zámek déle než 30 s (ruční
  `sqlite3` s otevřenou transakcí). Zavři ho.
- `schema version … is newer` — návrat na starší kód; `shpd-mail doctor`
  hlásí FAIL u `journal.db`, řešení `shpd-mail upgrade`.
- `disk I/O error`, `database or disk is full` — `df -h /var/lib/shipard-mail-router`.
- `buffer full, write too slow` — zápis nestíhá (zaseknutý disk); buffer
  drží nejvýš 10 000 verdiktů a nejstarší zahazuje.

Po odstranění příčiny se deník zapisuje zase sám od další dávky (policy
soubor po chybě otevře znovu); restart není potřeba. Zahozené verdikty se
nevrátí.

## `trace` nenajde zprávu, kterou odesílatel poslal

Postupně:

1. **Časové okno** — výchozí `--since 24h`. Zkus `--since 7d`; deník
   sahá nejdál `journal.retention_days` (30 dní).
2. **Jiný klíč** — odesílatel mohl poslat z jiné adresy (alias, přeposílání,
   SRS `SRS0=…@`). Hledej podle příjemce, zdroje dat
   (`trace firma-xyz --since 2d`) nebo Message-ID z odeslané zprávy
   (`trace '<…@…>'`).
3. **Odmítl ji Postfix před policy** — cizí doména (`Relay access denied`),
   velikost, TLS, blacklist:
   ```bash
   sudo shpd-mail trace alice@example.org --postfix --since 2d
   ```
4. **Nedorazila vůbec** — ani `--postfix` nic: MX záznam domény neukazuje
   na tento server, nebo zprávu zahodil odesílající server (požádej
   odesílatele o bounce nebo log jeho serveru).
5. **Verdikt je, zpráva ve frontě ne** (`OK`, „not in the queue“): Postfix
   ji ještě nedoručil přes LMTP (`postqueue -p`, `shpd-mail logs --postfix`),
   nebo už ji smazal úklid (doručená před víc než `retention_days`).
6. **Zpráva je, verdikt ne** — deník se v tu chvíli nezapisoval (viz
   [výše](#deník-se-nezapisuje-journal_write_failed)), nebo jde o zprávu
   přijatou před upgradem na etapu 2.

## Mail bez Message-ID

Dedup funguje jen když mail má RFC `Message-ID`. Bez něj každý enqueue vytvoří
nový řádek (klíč je `nomid-<uuid4>`). Postfix retry ale takto může vyrobit
duplikát. Starý Shipard (`target: legacy`) dostane `nomid-…` jako
`X-Idempotency-Key` (je tam povinný) — chrání tedy jen opakování téže
položky fronty, ne duplikát z Postfixu. Řešení (mimo MVP): fallback hash ze `(sender, subject, date,
body-prefix)`.

## Queue roste nekontrolovaně (`pending` stoupá)

1. Ověř, že worker běží: `sudo shpd-mail status`.
2. Ověř, že shpd endpoint odpovídá: `curl -I <api_url>/api/v1/_mail/incoming`.
3. Zkontroluj, jestli worker neběží v retry loopu:
   ```bash
   sudo shpd-mail queue list --state pending      # sloupec RETRY a poslední chyba
   sudo shpd-mail queue show <id>                 # historie pokusů jedné zprávy
   ```
4. Pokud je `attempt_count > 0` pro všechny → problém na shpd straně.
5. Pokud je `attempt_count = 0` pro všechny a pending jen roste → worker
   nedequeue-uje, restart: `systemctl restart shipard-mail-router-worker`.

Alert při `pending > queue_size_threshold` (default 100) pošle mail adminovi.

## Falešně pozitivní spam

**Symptom:** odesílatel hlásí `554 5.7.1 Spam message rejected`, nebo
zpráva dorazila do zdroje dat s `X-Spam: Yes`, a spam to není.

**Diagnóza:**

```bash
sudo shpd-mail trace alice@example.org --since 2d   # skóre a hlavní symboly
sudo grep <queue ID> /var/log/rspamd/rspamd.log      # všechny symboly se skóre
```

Symptomy ukážou, co skóre vyhnalo: RBL (adresa odesílatele na
blacklistu), `R_SPF_FAIL`/`DMARC_POLICY_REJECT` (chyba v DNS odesílatele),
`MIME_BAD_EXTENSION`, `BAYES_SPAM` …

**Fix** — vždy v `/etc/rspamd/override.d/` nebo v mapách, nikdy
v `local.d/` (ten přepíše upgrade):

- Jednorázově odesílatel s rozbitým DNS: řekni mu, ať si SPF/DMARC opraví;
  zpráva odmítnutá při SMTP se odesílateli vrátila, nic se neztratilo.
- Trvalá výjimka pro odesílatele nebo jeho server: modul `multimap`
  (whitelist podle `from`, IP nebo domény) v `/etc/rspamd/local.d/`
  **pod jiným jménem**, než jsou soubory routeru (např.
  `multimap.conf` — router ho nevlastní), pak `rspamadm configtest`
  a `systemctl restart rspamd`.
- Prahy (`reject = 15`, `add_header = 6`) patří routeru; změna pro celý
  stroj = změna `deploy/rspamd/local.d/actions.conf` v repu (rozhodnutí
  #208 D15), ne úprava na stroji.

Router samotný o spamu nerozhoduje — `shpd-mail queue`, `dlq` ani
`retry` tu nepomohou, zpráva do fronty nikdy nedorazila.

## ClamAV a paměť

**Symptom:** hosting hlásí `router_service_down` pro `clamd`, `status`
ukazuje `clamav-daemon.service` jako `failed`; v `journalctl -k`
`Out of memory: Killed process … (clamd)`.

**Příčina:** `clamd` drží signatury v paměti — kolem 1 GB RSS, při
obnově signatur (`freshclam` → reload) chvíli i víc. Na stroji pod 2 GB
RAM nebo s limitem kontejneru se nevejde. Pošta mezitím prochází
neskenovaná (`CLAM_VIRUS_FAIL`), nic se neztrácí.

**Fix:**

- Víc paměti pro stroj nebo kontejner, pak
  `sudo systemctl restart clamav-daemon`.
- Nebo antivir vypnout: v `config.yaml` `antispam: {antivirus: false}`
  a `sudo shpd-mail install` — ClamAV se zastaví a vypne, rspamd přestane
  skenovat a report i `doctor` ho přestanou hlídat.
- `ConcurrentDatabaseReload no` v `/etc/clamav/clamd.conf` sníží špičku
  při reloadu signatur (za cenu krátké pauzy ve skenování).

## Zastaralé signatury ClamAV

**Symptom:** `clamd` běží, ale nové viry neodmítá; v `journalctl -u
clamav-daemon` `This ClamAV installation is OUTDATED` nebo
`Database ... is older than 7 days`.

**Diagnóza:**

```bash
systemctl status clamav-freshclam              # běží? (report: freshclam)
journalctl -u clamav-freshclam -n 50 --no-pager
ls -la /var/lib/clamav/                        # stáří daily.cvd / daily.cld
```

**Příčina:** `freshclam` neběží, nebo nedosáhne na `database.clamav.net`
(firewall, DNS, rate limit CDN — `429` v logu znamená příliš časté
stahování, typicky po ručním opakovaném spouštění).

**Fix:** `sudo systemctl restart clamav-freshclam`; při `429` počkej
(freshclam si sám prodlouží interval). Signatury se nahrají bez restartu
`clamd` (`SelfCheck`).

## Po reboot kontejneru mail-router nestartuje

**Typická příčina po LXC restartu:** pořadí služeb. Bind mount vyžaduje, aby
router už vytvořil `/run/shipard-mail-router/`. Při bootu to probíhá paralelně.

**Fix:** přidej explicitní dependency jako drop-in (unit v
`/etc/systemd/system/` přepíše `shpd-mail upgrade` a `doctor` ruční úpravu
hlásí jako rozdíl proti repu):

```bash
sudo systemctl edit shipard-mail-router-receiver.service
```

```ini
[Unit]
After=network.target local-fs.target
```

Pokud reboot neprochází ani s tímhle, mount se asi provede dřív než router.
`fstab` řádka s `nofail` jako mount option pomůže: systemd kontejner
neseknout, pokud mount na začátku selže.

```
/run/shipard-mail-router  /var/spool/postfix/var/run/shipard-mail-router  none  bind,nofail  0 0
```

Po prvním startu routeru pak ručně
`sudo mount /var/spool/postfix/var/run/shipard-mail-router` (ne `mount -a`).
