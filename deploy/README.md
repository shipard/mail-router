# Deployment — shipard-mail-router

Čistý kontejner s Ubuntu 26.04 LTS → funkční mail-router. Všechno, co jde
udělat skriptem, dělá `shpd-mail install`; ručně zůstává DNS, TLS
a `main.cf` Postfixu.

## 1. Prerekvizity

Nakonfiguruj DNS: `mail.shipard.email` a `MX` pro `shipard.email` směrují
na IP tohoto kontejneru. TLS cert přes certbot:

```bash
sudo apt-get install -y certbot
sudo certbot certonly --standalone -d mail.shipard.email
```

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
  do skupiny `shipard-mail-router`.

**Službu nespouští** a na konci vypíše další kroky.

## 3. Konfigurace

### `/etc/shipard-mail-router/config.yaml`

Defaultní hodnoty jsou dobré; nastav `alerts.to_addresses`. Ověření:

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

`main.cf` zůstává ruční krok: merge bloku „shipard-mail-router“
z [`postfix/main.cf.example`](postfix/main.cf.example) do
`/etc/postfix/main.cf` — nenahrazuj celý soubor. Pak:

```bash
sudo systemctl restart postfix   # restart i kvůli nové skupině
```

`shpd-mail doctor` kontroluje `virtual_transport`,
`smtpd_recipient_restrictions` (policy server) a `virtual_mailbox_domains`
proti `hosts` z lookupu.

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
`daemon-reload` → restart `shipard-mail-router.target` jen při změně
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

`upgrade` nesahá na mounty ani na `/etc/shipard-mail-router/`. Nová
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
