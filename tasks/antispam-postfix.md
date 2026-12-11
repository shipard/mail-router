# Antispam, antivir a správa Postfixu (#208 etapa 4)

**Stav:** hotovo — 2026-12-11, #208 D15–D22, ověřeno na testovacím serveru

> **Výsledek (2026-12-11).** Verze 0.4.0. Hotové: zápis z fáze DATA a
> přesné párování v `trace`, historie rspamd v `trace`, konfigurace
> rspamd v `deploy/rspamd/local.d/`, `shpd-mail postfix check|apply`,
> služby antispamu v reportu, `status` a `doctor` a kontrola TLS a DNS.
>
> Verze na testovacím serveru (Ubuntu 26.04.1, balíky distribuce):
> **rspamd 3.8.1** (`3.8.1-1.2ubuntu3`), Redis 8.0.5, unbound 1.24.2,
> ClamAV 1.5.5, Postfix 3.10.6.
>
> Paměť (cgroup `MemoryCurrent` po minutách provozu, pár zpráv):
>
> | | s ClamAV | bez ClamAV |
> |---|---|---|
> | `clamd` | 960 MiB | — |
> | `freshclam` | 165 MiB | — |
> | `rspamd` | 101 MiB | 67 MiB |
> | Redis, unbound, Postfix | 8 + 18 + 20 MiB | 9 + 18 + 13 MiB |
> | celý stroj (`free`, used) | 1216 MB | 187 MB |
>
> Ověřeno na testovacím serveru (zprávy přes `swaks` z vývojového stroje,
> tedy mimo `mynetworks`):
> - `upgrade` z 0.3.1 doinstaloval balíky, nasadil konfiguraci rspamd,
>   zapnul ClamAV a hook certbotu. `install` na existující instalaci
>   a `postfix apply` proběhly a `doctor` skončil bez FAIL. Zůstala
>   2 WARN: MX testovací domény neukazuje na testovací stroj a stroj nemá
>   veřejnou adresu.
> - GTUBE → `554 5.7.1 Gtube pattern`, EICAR → `554 5.7.1 clamav: virus
>   found: "Eicar-Signature"`. `trace` u EICAR vypíše `reject, score 8.4
>   / 15 virus: Eicar-Signature`. U GTUBE (rspamd ho do historie
>   nezapisuje) odkáže na `--postfix`, který ukáže `milter-reject`.
> - Čistá zpráva s podvrženými `X-Spam: No`, `X-Spamd-Result`
>   a `X-Spamd-Bar` dorazila do zdroje dat (HTTP 201) jen s hlavičkami
>   rspamd. `X-Spam: Yes` od skóre 6 bylo ověřeno při průzkumu
>   s dočasně sníženým prahem a je ve zprávě jen jednou.
> - Zpráva pro jednoho příjemce má v `trace` `link = queue_id`, ne odhad.
> - Zastavený `clamd` (služba i socket): zpráva s přílohou prošla
>   (`CLAM_VIRUS_FAIL`), report poslal `clamd: inactive` a `alerts-run`
>   v hostingu vývojového serveru vytvořil nový nález
>   `router_service_down`. Po startu `clamd` a dalším reportu se nález
>   vyřešil. Druhý nález téhož checku existoval už dřív a s testem nesouvisí.
> - Ruční `postconf -e` dvou spravovaných klíčů: `postfix check` ukázal
>   rozdíl (exit 1, `doctor` 2× FAIL) a `apply` ho vrátil i se zálohou.
> - `upgrade` na dočasné větvi se změněným `options.inc` soubor nasadil
>   a rspamd restartoval. Po návratu na `stable` `doctor` hlásil rozdíl
>   a `install` ho opravil.
> - `antispam.antivirus: false` + `install`: `antivirus.conf` s `enabled =
>   false`, ClamAV zastavený a vypnutý, `clamd` ani `freshclam` nejsou
>   v reportu ani v `doctor`. Pak zpět na `true`.
> - TLS kontrola `doctor` proti snakeoil certifikátu stroje: OK, pokrývá
>   `myhostname`.
>
> Neproběhlo:
> - Varování `postfix_domains_out_of_sync` z lookup-sync. Testovací server
>   lookup-sync nemá nastavený, ověřují to jen unit testy.
> - Vydání certifikátu certbotem a běh deploy hooku: stroj není dosažitelný
>   zvenku. Použil jsem snakeoil.
> - Vrácení zálohy po neúspěšném `postfix check` jen v unit testech, na
>   serveru jsem `main.cf` záměrně nerozbíjel.
> - Detail zdroje dat v UI jsem neotevřel. Doručení potvrdila odpověď
>   201 s id zprávy.
>
> Odchylky a doplnění zadání:
> - **Historie rspamd 3.8 nemá queue ID** (ověřeno: řádek má
>   `message-id`, `sender_smtp`, `rcpt_smtp`, `unix_time` a `size`, `qid`
>   je jen v `/var/log/rspamd/rspamd.log`). `trace` zprávu hledá podle
>   odesílatele, příjemce, času (±2 min) a velikosti. `size` z dotazu
>   END-OF-MESSAGE se shoduje se `size` v historii, takže rozliší i tři
>   zprávy z téže sekundy (na serveru je čas sám nerozlišil, oprava
>   `2ae01a9`). Historie se čte až po 2 minutách (`ANTISPAM_AFTER`).
> - Pořadí v Postfixu ověřené na serveru: `smtpd_end_of_data_restrictions`
>   se vyhodnotí **před** verdiktem milteru. Zpráva odmítnutá antispamem
>   proto zápis z fáze DATA má.
> - Policy odpoví `DUNNO` na každý stav kromě RCPT, nejen na
>   END-OF-MESSAGE. Zapisuje jen END-OF-MESSAGE.
> - `milter_headers` má `skip_local = false` a `skip_authenticated =
>   false`. Bez toho by zpráva z `10.0.0.0/8` (rspamd `local_addrs`)
>   hlavičky nedostala.
> - Na Ubuntu startuje `clamav-daemon` socketem, a dokud se na něj nikdo
>   nepřipojí, je `inactive`. Hosting by to hlásil jako výpadek.
>   `install` proto zapíná přímo službu (`enable --now`). Při
>   `antivirus: false` ClamAV zastaví a vypne (zadání to neříkalo, bez
>   toho by na malém stroji paměť dál zabíral).
> - Reverzní DNS se kontroluje jen pro **veřejné** A/AAAA adresy
>   `myhostname`. Resolver vrací pro jméno stroje 127.0.1.1. Nová volba
>   s veřejnou adresou není potřeba.
> - `postfix.tls_cert` a `tls_key` jsou volitelné. Bez nich se TLS klíče
>   nespravují a `doctor` dá WARN.
> - Upozornění routeru jdou přes SMTP na `localhost:25`, takže
>   `smtpd_milters` je **skenuje**. `non_smtpd_milters` prázdné se týká
>   jen lokálního `sendmail`.
> - `deploy/postfix/main.cf.example` zanikl a tabulka klíčů je
>   v `deploy/README.md` → Postfix.

> PRD pro jednu Claude Code session. Design issue
> [#208](https://github.com/shipard/shipard/issues/208) v hlavním repu,
> rozhodnutí **D15–D22** (rozpracování D7). Navazuje na
> `tasks/receipt-journal.md` (deník, U13) a `tasks/hosting-report.md`
> (report, `services`). Kontrakt reportu `shipard:docs/hosting.md` §5.3a se
> nemění.
>
> Ověřuje se **jen na testovacím serveru** z `CLAUDE.local.md`
> (Ubuntu 26.04). Nasazení na mail-router pokusného hostingu, kterým teče
> skutečná pošta, a doména `shpd.cz` nejsou součástí tasku. Dělá je člověk
> spolu s chatem.

## Cíl

1. Postfix před routerem filtruje spam a viry. Nástrojem je rspamd jako
   milter, s ClamAV, lokálním Redisem a lokálním resolverem.
2. Správce nastaví Postfix jedním příkazem a nemusí ručně slučovat
   `main.cf`: `shpd-mail postfix check|apply`.
3. `trace` páruje verdikt se zprávou přesně, i když má zpráva jednoho
   příjemce (U13). Když zprávu odmítl antispam, `trace` to řekne.
4. Hosting vidí, že antispam běží. Služby přibudou do `services`
   v reportu.
5. Router hlídá platnost certifikátu TLS a DNS svých domén.

## Výchozí stav

- `install` Postfix nainstaluje, ale `main.cf` nemění (U4).
  Konfigurace se ručně slučuje podle `deploy/postfix/main.cf.example`.
  `doctor_main_cf` hlídá transport, policy a pokrytí domén z lookupu.
- Policy server zná jen fázi RCPT. Dotaz ve fázi END-OF-MESSAGE by dnes
  dostal `reject` s důvodem `empty_recipient`, protože tam
  `recipient` často chybí.
- U zprávy pro jednoho příjemce `trace` páruje verdikt jen odhadem
  (±2 min). Postfix u prvního RCPT ještě nemá queue ID
  (`docs/architecture.md` → Propojení verdiktu a zprávy).
- `report.services()` hlásí jen jednotky routeru.

## Upřesnění (U30–U41)

Navazují na #208 D15–D22 a U1–U29.

- **U30 — balíčky.** Do `deploy/packages.txt` přidej `rspamd`,
  `redis-server`, `unbound`, `clamav-daemon`, `clamav-freshclam`,
  `certbot` a `bind9-dnsutils` (`dig` pro `doctor`). Bere se balík
  distribuce Ubuntu 26.04, ne repozitář rspamd. Verzi rspamd zapiš do
  výsledku tasku.
- **U31 — konfigurace rspamd patří routeru.** Soubory jsou v repu
  v `deploy/rspamd/local.d/` a `install` / `upgrade` je kopírují do
  `/etc/rspamd/local.d/`. Při změně obsahu se rspamd restartuje.
  - Router vlastní jen vyjmenované soubory. Každý začíná komentářem
    „spravuje shpd-mail, přepíše upgrade; vlastní úpravy do
    `/etc/rspamd/override.d/`“.
  - `doctor` hlásí rozdíl proti repu. Na jiné soubory v `local.d/` ani
    nikde jinde router nesahá.
  - Minimálně jde o tyto soubory: `actions.conf`, `greylist.conf`,
    `redis.conf`, `options.inc`, `worker-proxy.inc`,
    `milter_headers.conf` a `antivirus.conf`.
    - `options.inc`: DNS přes lokální unbound `127.0.0.1`.
    - `worker-proxy.inc`: milter na `127.0.0.1:11332`, `self_scan`.
- **U32 — akce (D15).** `reject = 15`, `add_header = 6`, greylisting
  vypnutý (`greylist.conf` `enabled = false`, akce `greylist` bez prahu).
  Prahy jsou v `actions.conf`, ne v kódu.
- **U33 — hlavičky (D22, #211).** `milter_headers` přidá
  `X-Spamd-Result`, `X-Spam` a `X-Spamd-Bar`. **Hlavičky se stejnými
  jmény, které přišly zvenku, odstraní** (volba `remove`). Shipard jim
  bude věřit (#211), takže je nesmí jít podvrhnout. Ověř to testem
  s podvrženou hlavičkou.
- **U34 — antivir (D16).** Modul `antivirus` s ClamAV přes socket
  `clamd`, `action = "reject"`, skenují se přílohy (MIME části).
  - Selhání skeneru zprávu neodmítne. Ověř se zastaveným `clamd`: zpráva
    projde a report hlásí `clamd` jako neaktivní.
  - Volba `antispam.antivirus` v `config.yaml` (výchozí `true`)
    umožní antivir vypnout na malém stroji. Vypnutý = soubor
    `antivirus.conf` s `enabled = false` a `clamd` není v reportu ani
    v `doctor`.
  - Spotřebu paměti s ClamAV na testovacím serveru zapiš do výsledku.
- **U35 — `shpd-mail postfix check|apply` (D17).**
  - Spravované klíče a jejich hodnoty skládá jedna funkce, ne dvě kopie
    pro `check` a `apply`: `virtual_mailbox_domains` (D18),
    `virtual_transport`, `smtpd_recipient_restrictions`,
    `smtpd_end_of_data_restrictions` (U37), `smtpd_milters`
    (`inet:127.0.0.1:11332`), `non_smtpd_milters` (prázdné — lokální
    upozornění routeru se neskenují), `milter_default_action = accept`,
    `milter_protocol = 6`, `message_size_limit`, `smtpd_tls_cert_file`
    a `smtpd_tls_key_file`.
  - Hodnoty pochází z nové sekce `postfix:` v `config.yaml`
    (`tls_cert`, `tls_key`, `message_size_limit`, výchozí 25 MB) a
    z lookupu.
  - `check` vypíše rozdíl `klíč: teď → má být` a skončí exit 1, když
    nějaký je. `doctor` volá týž výpočet místo dnešních kontrol
    v `doctor_main_cf`.
  - `apply`:
    1. záloha `main.cf` do `/etc/postfix/main.cf.shpd-mail-<čas>`,
    2. `postconf -e` jen u klíčů s rozdílem,
    3. `postfix check`,
    4. `systemctl reload postfix`.

    Při chybě `postfix check` vrátí zálohu a skončí chybou.
  - Ostatních klíčů `main.cf` se `apply` nedotkne. `install` dál
    `main.cf` nemění, jen na konci napíše, ať se spustí
    `shpd-mail postfix apply`.
  - `deploy/postfix/main.cf.example` zanikne, nebo zůstane jen jako
    odkaz na verb.
- **U36 — domény (D18).** `virtual_mailbox_domains` = `hosts`
  z lookupu, seřazené, oddělené čárkou. Prázdný lookup = chyba `apply`,
  nikdy prázdná hodnota.
  - `lookup-sync` po zápisu nového lookupu porovná `hosts` s
    `postconf -h virtual_mailbox_domains`. Rozdíl = varování v logu
    `postfix_domains_out_of_sync` s počtem, ne pád.
  - Postfix se nikdy nereloaduje sám.
- **U37 — policy ve fázi DATA (D19).**
  `smtpd_end_of_data_restrictions = check_policy_service { unix:/var/run/shipard-mail-router/policy.sock, default_action=DUNNO }`.
  - Policy server u `protocol_state=END-OF-MESSAGE` **vždy odpoví
    `DUNNO`** a nikdy nevrátí odmítnutí. Do deníku zapíše `instance`,
    `queue_id`, `recipient_count`, `size` a čas.
  - Zápis jde do nové tabulky v migraci schématu, týmž dávkovým zápisem
    jako verdikty (U10). Chyba zápisu odpověď nemění.
  - Verdikty RCPT téže `instance` tím dostanou queue ID. `trace` páruje
    přesně a odhad zůstává jen pro záznamy bez zápisu z fáze DATA
    (starší data).
  - Denní počty reportu (`report_counts`) se nemění.
- **U38 — `trace` a antispam.** Zpráva má zápis z fáze DATA, ale nemá
  řádek fronty, a uplynulo víc než pár minut. Pak `trace` zkusí historii
  rspamd: controller na `127.0.0.1:11334`, jen z localhostu, bez hesla.
  Najde ji podle queue ID a vypíše akci, skóre a symboly virů nebo
  hlavní symboly spamu.
  - Historie rspamd je krátká. Když tam zpráva není, `trace` napíše
    „Postfix zprávu převzal, do routeru nedorazila — nejspíš ji odmítl
    antispam; viz `trace --postfix`“.
  - Nedostupný controller není chyba `trace`.
- **U39 — služby v reportu (D20).** `report.services()` přidá
  `postfix`, `rspamd`, `redis` a `unbound`, a `clamd` a `freshclam`,
  jen když je antivir zapnutý. Jména jsou krátká, bez `.service`.
  `status` a `doctor` ukazují tytéž služby. Hosting je hlídá beze
  změny kódu.
- **U40 — TLS (D21).**
  - `doctor` přečte certifikát ze `postfix.tls_cert` přes `openssl`:
    méně než 14 dní do konce platnosti je chyba, méně než 30 dní
    varování. Certifikát, který nepokrývá `myhostname` Postfixu, je
    varování.
  - `install` nainstaluje deploy hook
    `/etc/letsencrypt/renewal-hooks/deploy/shpd-mail-postfix`
    (`systemctl reload postfix`) jako soubor, který patří routeru.
  - Vydání certifikátu (certbot, port 80, jméno stroje) je ruční krok
    v `docs/operations.md`.
- **U41 — DNS (D21).** `doctor` pro každou doménu z lookupu přes `dig`
  ověří, že MX ukazuje na `myhostname` Postfixu. Odchylka je jen
  varování. Kontroluje i reverzní záznam veřejné adresy, pokud ji zná.
  - `docs/operations.md` popíše záznamy obecně: MX, SPF `v=spf1 -all`,
    DMARC `p=reject` pro doménu, která neposílá, a PTR.
  - Konkrétní jména a adresy do repa nepatří.

## Co je potřeba udělat

1. **Schéma a policy (U37).** Migrace, zápis z fáze DATA, testy.
2. **`trace` (U37, U38).** Přesné párování a historie rspamd
   s vyměnitelným klientem pro testy.
3. **Konfigurace rspamd (U30–U34).** Soubory v `deploy/rspamd/`,
   instalace v `install` / `upgrade`, kontrola v `doctor`, sekce
   `antispam` v `config.yaml`.
4. **`shpd-mail postfix` (U35, U36).** Výpočet klíčů, `check`, `apply`
   a `doctor`. Varování v `lookup-sync`.
5. **Report, `status` a `doctor` (U39–U41).**
6. **Dokumentace.**
   - `docs/operations.md`: první instalace s antispamem, certbot, DNS,
     `postfix apply`, co dělat, když hosting hlásí `rspamd` nebo `clamd`
     neaktivní, jak zjistit, proč byla zpráva odmítnuta.
   - `docs/architecture.md`: milter v toku zprávy, druhý dotaz policy,
     přesné párování.
   - `docs/troubleshooting.md`: falešně pozitivní spam, plná paměť
     s ClamAV, zastaralé signatury.
   - `deploy/README.md`.
   - `CLAUDE.md`, pokud vyjmenovává procesy nebo soubory mimo repo.

## Mimo rozsah

- Nasazení na pokusný hosting a doména `shpd.cz`.
- Zobrazení spamu v Shipardu (#211).
- Denní počty zpráv odmítnutých antispamem v reportu. Vyžadují změnu
  kontraktu §5.3a, až bude jasné, odkud je spolehlivě brát.
- Učení Bayes, DKIM a odchozí pošta (#204).
- Doručení do starého systému (D6).

## Hotovo když

- [x] `pytest`, `ruff check` a `shellcheck` zelené. Nové testy:
      - policy u END-OF-MESSAGE vždy `DUNNO` včetně chyby deníku;
      - migrace;
      - `trace` páruje přesně zprávu pro jednoho příjemce;
      - `trace` s historií rspamd i bez ní;
      - výpočet klíčů Postfixu (domény z lookupu, prázdný lookup =
        chyba, vypnutý antivir);
      - `check` a `apply` nad vyměnitelným `postconf`, včetně vrácení
        zálohy;
      - `services()` s antivirem i bez něj;
      - kontrola certifikátu (platnost, jméno);
      - porovnání domén v `lookup-sync`.
- [x] Na testovacím serveru (Ubuntu 26.04, zdroj dat podle
      `CLAUDE.local.md`) proběhla tato ověření:
      - `install` a `postfix apply` na existující instalaci a `doctor`
        bez chyb;
      - zpráva GTUBE i zpráva s EICAR se odmítnou při SMTP a `trace`
        řekne proč;
      - čistá zpráva dorazí do zdroje dat s hlavičkami rspamd a podvržené
        `X-Spam*` zvenku jsou pryč;
      - zpráva pro jednoho příjemce má v `trace` přesné párování;
      - zastavený `clamd` → zpráva projde, report hlásí `clamd`
        neaktivní a hosting vývojového serveru vytvoří nález
        `router_service_down`;
      - `postfix check` po ručně změněném klíči ukáže rozdíl a `apply`
        ho vrátí;
      - `upgrade` s upravenou konfigurací rspamd v repu ji nasadí a
        rspamd restartuje.
- [x] Ve výsledku tasku je verze rspamd, spotřeba paměti s ClamAV
      a bez něj, a co z ověření neproběhlo.
- [x] Commity česky s prefixem typu a oblasti a `#208`. **Push jen na
      pokyn.**
- [x] Hlavička `**Stav:**` tohoto tasku a
      `python3 scripts/tasks-index.py` ve stejném commitu jako poslední
      kód.
