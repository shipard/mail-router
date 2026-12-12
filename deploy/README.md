# Deployment — shipard-mail-router

Čistý kontejner s Ubuntu 26.04 LTS → funkční mail-router s antispamem
a antivirem před sebou. Všechno, co jde udělat skriptem, dělá
`shpd-mail install` a `shpd-mail postfix apply`; ručně zůstává DNS
a vydání certifikátu.

## 1. Prerekvizity

- **Paměť:** ClamAV si bere kolem 1 GB RAM a rspamd zhruba 0,5 GB. Na
  menším stroji vypni antivir (`antispam.antivirus: false`, viz §3).
- **Jméno stroje a DNS:** stroj má veřejné jméno (Postfix `myhostname`),
  MX záznamy domén z lookupu ukazují na něj a jeho adresa má reverzní
  záznam zpátky na totéž jméno. Záznamy obecně popisuje
  `docs/operations.md` → DNS.
- **Certifikát** se vydává až po instalaci (certbot nainstaluje `install`),
  nebo se nasadí ručně (wildcard spravovaný jinde), viz
  `docs/operations.md` → TLS.

## 2. Instalace

```bash
sudo apt-get install -y git
sudo git clone https://github.com/shipard/mail-router /opt/shipard-mail-router/src
sudo /opt/shipard-mail-router/src/bin/shpd-mail install
```

Klon musí ležet v `/opt/shipard-mail-router/src` — z něj dělá `upgrade`
`git pull`. `install` je idempotentní (druhé spuštění nic nezmění) a:

- doinstaluje chybějící OS balíčky z [`packages.txt`](packages.txt)
  (Python, git, Postfix, sqlite3, …),
- založí uživatele `shipard-mail-router` a předá mu klon,
- vytvoří `/opt/shipard-mail-router/venv` a nainstaluje balíček
  (needitovatelně — běžící služby nevidí rozpracovaný pull),
- vytvoří symlink `/usr/bin/shpd-mail`,
- zkopíruje šablony [`config.example.yaml`](config.example.yaml)
  a [`lookup.example.json`](lookup.example.json) do
  `/etc/shipard-mail-router/` — **jen když cíl chybí**, nikdy nepřepíše,
- nainstaluje systemd unity z [`systemd/`](systemd/) a udělá `daemon-reload`,
- přidá bind mount socketů do chrootu Postfixu do `/etc/fstab`
  (připojí ho, jen když ještě připojený není) a přidá uživatele `postfix`
  do skupiny `shipard-mail-router`,
- zkopíruje konfiguraci rspamd z [`rspamd/local.d/`](rspamd/local.d/)
  do `/etc/rspamd/local.d/` a při změně rspamd restartuje (viz
  [Antispam](#4a-antispam-a-antivir)),
- podle `antispam.antivirus` zapne, nebo zastaví a vypne ClamAV
  (`clamav-daemon`, `clamav-freshclam`),
- nainstaluje deploy hook certbotu
  `/etc/letsencrypt/renewal-hooks/deploy/shpd-mail-postfix`
  (z [`letsencrypt/`](letsencrypt/)), který po obnově certifikátu
  reloadne Postfix.

**Službu nespouští** a `main.cf` Postfixu nemění — na konci vypíše další
kroky, mezi nimi `shpd-mail postfix apply`.

## 3. Konfigurace

### `/etc/shipard-mail-router/config.yaml`

Defaultní hodnoty jsou dobré; nastav `alerts.to_addresses` a po vydání
certifikátu `postfix.tls_cert` a `postfix.tls_key`. Ověření:

```bash
sudo shpd-mail config-check
```

Validace je jedna pro start služeb, `config-check` i `doctor`: chybějící
povinný klíč, špatný typ nebo záporná hodnota = chyba s cestou klíče
(`worker.backoff: …`), neznámý klíč = varování.

### `/etc/shipard-mail-router/lookup.json`

```json
{
  "hosts": ["shipard.email"],
  "data_sources": {
    "firma-xyz": {
      "api_url": "https://shpd.firma-xyz.cz",
      "api_token": "shpd_ak_..."
    }
  }
}
```

- `hosts` — domény, které router přijímá (musí odpovídat
  `virtual_mailbox_domains` v Postfixu; `doctor` to kontroluje).
- `data_sources[<ds_id>]` — každý DS (hash-id i web-id slug) má `api_url`
  (origin bez cesty) a `api_token`.

Změny souboru se načtou za běhu (mtime poll), restart není potřeba.
Jak router adresu vidí: `sudo shpd-mail lookup show firma-xyz+faktury@shipard.email`.

### Automatická synchronizace z hostingu (lookup-sync)

Místo ručních úprav může `lookup.json` plnit hosting: sekce `lookup_sync`
v `config.yaml` (viz `config.example.yaml`) + timer
`shipard-mail-router-lookup-sync.timer` (běh à 2 min). Proces stáhne
`GET /_hosting/mail/lookup` s klíčem routeru (`shpd_hk_…`, vydá
`shpd-ds hosting-router-key --generate` na hosting DS), obsah zvaliduje
a atomicky přepíše `lookup.json` — mtime watch ho načte bez restartu.
ETag cache (`lookup.json.etag`) drží běhy laciné (304).

Výpadek hostingu nevadí — router jede dál na poslední stažený lookup,
pošta se neztrácí. Ruční editace `lookup.json` zůstává možná, další
úspěšný sync ji ale přepíše.

Postup napojení na hosting: `shipard:docs/operations/mail-router.md`.

### Report do hostingu

Sekce `report:` v `config.yaml` (url, api_key — klíč routeru, typicky
tentýž jako v `lookup_sync`) + timer `shipard-mail-router-report.timer`
(à 5 min): router hostingu posílá stav a denní počty za 7 dní, bez
adres. Výpadek hostingu příjmu ani doručování nevadí. Zapnutí, obsah
reportu a chyby: `docs/operations.md` → Report do hostingu.

## 4. Postfix

Postfix běží chrootovaně pod `/var/spool/postfix/` a bez pomoci **nevidí**
sockety v `/run/shipard-mail-router/`. Bind mount v `/etc/fstab`
(viz [`fstab.example`](fstab.example)) a členství `postfix` ve skupině
routeru zařídí `shpd-mail install`.

Klíče `main.cf`, které router potřebuje, nastaví jeden příkaz
(#208 D17):

```bash
sudo shpd-mail postfix check     # klíč: teď → má být; exit 1, když se liší
sudo shpd-mail postfix apply     # záloha, postconf -e, postfix check, reload
sudo systemctl restart postfix   # jen po první instalaci — kvůli nové skupině
```

Router spravuje tyto klíče a nic jiného:

| Klíč | Hodnota | Odkud |
|---|---|---|
| `virtual_mailbox_domains` | `hosts` z lookupu, seřazené | `lookup.json`; prázdný lookup = chyba `apply` |
| `virtual_transport` | `lmtp:unix:/var/run/shipard-mail-router/lmtp.sock` | `lmtp_socket` |
| `smtpd_recipient_restrictions` | `permit_mynetworks, reject_unauth_destination, check_policy_service unix:…/policy.sock` | `policy_socket` |
| `smtpd_end_of_data_restrictions` | `check_policy_service { unix:…/policy.sock, default_action=DUNNO }` | druhý dotaz policy, vždy `DUNNO` (D19) |
| `smtpd_milters` | `inet:127.0.0.1:11332` | rspamd |
| `non_smtpd_milters` | prázdné | lokální `sendmail` se neskenuje |
| `milter_default_action` | `accept` | rspamd mimo provoz = pošta projde neskenovaná |
| `milter_protocol` | `6` | |
| `message_size_limit` | `26214400` | `postfix.message_size_limit` |
| `smtpd_tls_cert_file`, `smtpd_tls_key_file` | cesty k certifikátu | `postfix.tls_cert`, `postfix.tls_key`; bez nich se TLS nespravuje |

`apply` mění jen klíče s rozdílem. Před změnou uloží
`/etc/postfix/main.cf.shpd-mail-<čas>`, a když potom neprojde
`postfix check`, zálohu vrátí a skončí chybou. Ostatních klíčů se nedotkne
a Postfix sám od sebe nikdy nereloaduje — ani `lookup-sync`, když
z hostingu přijde nová doména (zaloguje `postfix_domains_out_of_sync`,
pak je na řadě `postfix apply`). `shpd-mail doctor` volá týž výpočet jako
`check`.

## 4a. Antispam a antivir

Před routerem běží **rspamd** jako milter Postfixu (#208 D15–D22), s
lokálním Redisem, lokálním resolverem unbound a ClamAV. Balíky jsou
z distribuce (Ubuntu 26.04: rspamd 3.8.1), ne z repozitáře rspamd.

- Spam od skóre 15 a zprávu s virem Postfix odmítne už při SMTP (`554
  5.7.1`), odesílající server dostane odmítnutí. Od skóre 6 projde
  s hlavičkou `X-Spam: Yes`. Greylisting je vypnutý.
- Každá zpráva, která projde, nese `X-Spamd-Result` a `X-Spamd-Bar`;
  stejnojmenné hlavičky a `X-Spam`, které přišly zvenku, rspamd odstraní —
  Shipard jim může věřit (#211).
- Antivir skenuje přílohy. Když `clamd` neběží, zpráva projde a report
  i `doctor` hlásí `clamd` jako neaktivní.

Router vlastní jen soubory z [`rspamd/local.d/`](rspamd/local.d/); každý
začíná komentářem „spravuje shpd-mail, přepíše upgrade“. `install`
a `upgrade` je přepíší, `doctor` hlásí rozdíl. **Vlastní úpravy patří do
`/etc/rspamd/override.d/`** (stejné jméno souboru), na ostatní soubory
v `local.d/` router nesahá.

Na malém stroji jde antivir vypnout v `config.yaml`:

```yaml
antispam:
  antivirus: false
```

a pak `sudo shpd-mail install`: `antivirus.conf` dostane `enabled = false`,
ClamAV se zastaví a vypne a report ani `doctor` ho nehlídají.

## 5. Spuštění

```bash
sudo systemctl enable --now shipard-mail-router.target shipard-mail-router-prune.timer

# volitelně — synchronizace lookup.json z hostingu (sekce lookup_sync):
sudo systemctl enable --now shipard-mail-router-lookup-sync.timer

# volitelně — report stavu a počtů do hostingu (sekce report):
sudo systemctl enable --now shipard-mail-router-report.timer
```

`shipard-mail-router-prune.timer` jednou denně maže obsah doručených
zpráv po `queue.prune_delivered_days` (výchozí 7) a metadata (řádky
fronty, pokusy, verdikty policy) po `journal.retention_days` (výchozí 30);
viz `docs/architecture.md` → Uchování.

Po **prvním** startu existuje `/run/shipard-mail-router/` a teprve teď
jde připojit bind mount (jen tenhle jeden, nikdy `mount -a`):

```bash
mountpoint -q /var/spool/postfix/var/run/shipard-mail-router \
    || sudo mount /var/spool/postfix/var/run/shipard-mail-router
```

Ověř:

```bash
sudo shpd-mail doctor     # OK / WARN / FAIL, exit 1 jen při FAIL
sudo shpd-mail status     # verze, git hash, unity, fronta, lookup
sudo shpd-mail logs -f
```

## 6. Smoke test

Jen proti zdroji dat s třídou `free` na vývojovém serveru — doručení
zprávy je zápis do zdroje dat.

```bash
deploy/test-mail.sh firma-xyz@shipard.email      # potřebuje swaks
sudo shpd-mail trace firma-xyz@shipard.email     # verdikt, doručení, id ve zdroji dat
sudo shpd-mail stats
sudo shpd-mail dlq
```

`test-mail.sh` posílá z localhostu, tedy z `mynetworks` — Postfix se pak
policy na RCPT neptá. Policy, antispam a hlavičky rspamd ověř zprávou
z jiného stroje (`swaks -s <stroj> -t <adresa> …`); testovací vzory
spamu a viru:

```bash
swaks -s <stroj> -t firma-xyz@shipard.email -f test@example.org \
    --body 'XJS*C4JDBQADN1.NSBN3*2IDNEN*GTUBE-STANDARD-ANTI-UBE-TEST-EMAIL*C.34X'
# → 554 5.7.1 Gtube pattern
printf '%s\n' 'X5O!P%@AP[4\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*' >eicar.com
swaks -s <stroj> -t firma-xyz@shipard.email -f test@example.org --attach @eicar.com
# → 554 5.7.1 clamav: virus found: "Eicar-Signature"
```

## 7. Upgrade

```bash
sudo shpd-mail upgrade --dry-run   # příchozí commity a plán, nic nemění
sudo shpd-mail upgrade
```

Sekvence (`shipard:docs/services.md` §4): čistý worktree a ne detached
HEAD → `git fetch` a výpis příchozích commitů → `git pull --ff-only` →
podmíněně: změna `deploy/packages.txt` → doinstalovat balíčky; změna
`pyproject.toml` → `pip install` se závislostmi; změna `mail_router/` →
`pip install --no-deps`; při změně kódu migrace `queue.db`
a `journal.db` (`admin schema-migrate`, jen přidává sloupce a tabulky —
běžící stará verze dál funguje); změna `deploy/systemd/` → unity a
`daemon-reload`; změna `deploy/rspamd/local.d/` → zkopírovat soubory
rspamd, při změně restart rspamd; změna `deploy/letsencrypt/` → deploy
hook certbotu → restart `shipard-mail-router.target` jen při změně
kódu nebo unit (a jen když běží) → zápis commitu do
`/opt/shipard-mail-router/revision` → `status`. Commit jen do `docs/`
služby nerestartuje. `--full` vynutí všechny kroky. `revision` zapíše
i `upgrade` bez nových commitů („Already up to date“).

Kroky po `git pull` dělá už **nově stažená** verze skriptu: běžící
`upgrade` ji po pullu spustí (`exec … upgrade --post-pull <starý commit>`,
interní volba) a ta si plán znovu spočítá z diffu starý commit → nový.
Krok, který nová verze přidá, proto proběhne hned při prvním upgradu.

**Upgrade z verze před 0.3.1:** tam ještě po pullu pokračuje stará
verze skriptu. Nové kroky (zápis `revision`, výpis timeru reportu ve
`status`) proto proběhnou až při dalším běhu. Spusť `sudo shpd-mail
upgrade` ještě jednou — skončí „Already up to date“ a `revision`
zapíše. Do té doby `status` bere commit z gitu.

**Upgrade na 0.4.0 (antispam):** `upgrade` doinstaluje balíky rspamd,
Redis, unbound, ClamAV, certbot a dig, nasadí konfiguraci rspamd, zapne
ClamAV a hook certbotu. Z verze před 0.3.1 po pullu pokračuje stará
verze skriptu, která tyto kroky nezná — tam ještě `sudo shpd-mail
install`. `main.cf` nemění — potom jednou `sudo shpd-mail postfix check`
a `sudo shpd-mail postfix apply`. `doctor` pak hlásí stav všech částí.

**Venv po upgradu OS (0.4.1):** `upgrade` před `git fetch` zkontroluje
venv. Když je vytvořený pro jinou verzi Pythonu než systémový `python3`
(major.minor, typicky po `do-release-upgrade`), smaže ho a vytvoří znovu;
když verze sedí, ale balíček nejde importovat, jen ho doinstaluje. Pak
`pip install` se závislostmi, migrace schématu a restart targetu — i když
žádné nové commity nejsou. `--dry-run` opravu jen vypíše. `install`
venv opraví stejně, jen bez restartu.

**Upgrade na 0.5.0 (doručení do starého Shipardu):** migrace `queue.db`
na verzi 3 (`attempts.target`) — návrat na starší verzi kódu pak procesy
odmítnou (`schema_too_new`). Lookup beze změny platí dál (chybějící
`target` = Nový Shipard); záznamy `"target": "legacy"` viz
`docs/operations.md` → Zdroj dat starého Shipardu.

`upgrade` nesahá na mounty, `/etc/shipard-mail-router/` ani `main.cf`
Postfixu (to dělá jen `postfix apply`). Nová
volba configu se v šabloně objeví, ale do existujícího configu ji musí
dopsat správce (`config-check` hlásí jen neznámé klíče, chybějící
volitelné mají default).

Návrat na starší commit po migraci schématu: procesy databázi novější
než kód odmítnou (`schema_too_new`) a `doctor` hlásí FAIL. Řešení je
upgrade zpět na novější verzi; schéma se dolů nemigruje.

## 8. Převod instalace z `install.sh`

Instalace z doby před `shpd-mail` (klon kdekoli, `sudo ./install.sh`) se
převede takto — config, lookup a fronta zůstanou, krátký výpadek příjmu
nevadí (Postfix poštu podrží a zkusí znovu):

```bash
sudo apt-get install -y git
sudo git clone https://github.com/shipard/mail-router /opt/shipard-mail-router/src
sudo /opt/shipard-mail-router/src/bin/shpd-mail install
sudo systemctl restart shipard-mail-router.target
sudo systemctl enable --now shipard-mail-router-prune.timer
sudo shpd-mail doctor
```

- `install` přepíše starý balíček ve venv novým z klonu a doinstaluje
  nové unity (úklidový timer); `fstab` a skupinu `postfix` jen ověří.
- Ruční cron s `prune-delivered`, pokud nějaký vznikl, smaž — dělá to timer.
- Starý klon (např. `/tmp/mail-router`) už není potřeba.

## 9. Troubleshooting

Viz [`docs/troubleshooting.md`](../docs/troubleshooting.md).
