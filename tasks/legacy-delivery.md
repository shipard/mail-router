# Doručení do starého Shipardu (#208 etapa 5)

**Stav:** hotovo — 2026-12-12, #208 D23–D29 (U47–U53), ověřeno na testovacím serveru proti starému Shipardu

Rozhodnutí #208 D23–D29 (komentář 2026-12-12), navazuje na D6 a #191 D11.
Krok 3 z D29: kontrakty jsou hotové, endpoint ve starém Shipardu dělá
task `shipard-old:modules/wkf/core/tasks/01-mail-router-incoming.md`.

## Co je potřeba udělat

Router dnes doručuje jen do Nového Shipardu (`POST <api_url>/api/v1/_mail/
incoming`, multipart s rozebranými poli). Zdroje dat starého Shipardu
přijímají surové `.eml` na vlastním vstupu. Lookup řekne, kam která adresa
patří, a worker pošle zprávu správným klientem. Fronta, deník, `trace`,
retry, dead letter, alerty a report zůstávají společné.

## Před implementací přečti

- `shipard:docs/hosting.md` §5.3 — odstavec **Druh cíle doručení**
  (`target`), checkout hlavního repa jen ke čtení
- `shipard-old:modules/wkf/core/docs/mail-router.md` — kontrakt vstupu
  starého Shipardu (repo `shipard/shipard-old`, větev `devel`; mělký klon
  jen ke čtení, nebo `gh api repos/shipard/shipard-old/contents/…?ref=devel`)
- `mail_router/client.py`, `worker.py`, `lookup.py`, `models.py`,
  `lookup_sync.py`, `trace.py`, `report.py`

## Upřesnění (U47–U53)

- **U47 — Lookup.** `DsConfig` dostane `target` (`shpd` / `legacy`).
  Chybějící pole = `shpd`. Jiná hodnota je **chyba** v `lookup_problems`
  (jedna implementace pro `LookupTable`, lookup-sync i `config-check`),
  takže neplatný lookup lookup-sync nezapíše a router jede na posledním
  platném. `lookup show <adresa>` a `config-check` druh cíle vypíšou.
- **U48 — Klient starého Shipardu.** Nová třída vedle `ShipardClient`
  (stejné rozhraní `send(...) -> DeliveryResult`): `POST
  <api_url>/papi/mailRouter?subAddress=<schránka>` (schránka URL-encoded,
  bez schránky parametr vynech), tělo = surové `.eml`, `Content-Type:
  message/rfc822`, `Authorization: Bearer <api_token>`,
  `X-Idempotency-Key` povinně (stejný klíč jako pro Nový Shipard). Odpověď
  má stejný tvar jako Nový Shipard — **vyhodnocení (`_interpret`) sdílej**,
  nekopíruj. Timeouty a síťové chyby stejně jako dnes (retry).
- **U49 — Worker.** Klienta vybírá podle `DsConfig.target` jedno místo
  (žádné `if legacy` rozházené po workeru). `message_id` z odpovědi jde do
  deníku jako dnes; `trace` u doručení ukáže druh cíle.
- **U50 — Report.** Formát `shpd.mailRouter.report.v1` se nemění: doručení
  do starého systému se počítají pod klíčem zdroje dat stejně jako ostatní.
  Hosting je dnes nezná (`unknownKeys`) — to je v pořádku, spáruje je až
  evidence starých zdrojů dat (#208 D28).
- **U51 — Dokumentace.** `docs/architecture.md` (dva klienti, výběr podle
  lookupu), `docs/operations.md` (lookup s `target`, ruční záznam starého
  zdroje dat, klíč vyrábí `shpd-app mail-router-key` ve starém zdroji dat),
  `docs/troubleshooting.md` (401 / 404 od starého systému), `README.md`
  a `deploy/lookup.example.json` (příklad záznamu `legacy`).
- **U52 — Rady `doctor` k TLS.** `mail_router/tls.py`: u certifikátu mimo
  `/etc/letsencrypt/` neradí certbot, ale ruční obnovu („renew the
  certificate and copy it to <cesta>, then systemctl reload postfix“;
  `docs/operations.md` → TLS, oddíl Certifikát nasazený ručně). Certbot
  zůstává u cest pod `/etc/letsencrypt/`. Test v `tests/unit/test_tls_dns.py`.
- **U53 — Verze 0.5.0.**

## Hotovo když

- [x] Unit testy: lookup s `target` (chybí / `shpd` / `legacy` / jiná
      hodnota = chyba), výběr klienta, požadavek klienta starého Shipardu
      (cesta, parametr, hlavičky, tělo), vyhodnocení odpovědí 201 / replay
      / 401 / 413 / 422 / 5xx / timeout.
- [x] Na testovacím serveru s ručním `lookup.json`: záznam `legacy` pro
      testovací zdroj dat starého Shipardu (`CLAUDE.local.md`), zpráva
      bez schránky a se schránkou doručena (201, `trace` ukáže
      `legacy` a `message_id`), opakované odeslání téže položky fronty
      (`queue retry`) → `idempotent_replay`, špatný klíč → dead letter
      s 401. Záznam `shpd` vedle toho dál doručuje do Nového Shipardu.
- [x] `lookup.json` s `"target": "neco"` → `config-check` chyba,
      lookup-sync ho nezapíše.
- [x] `doctor` u certifikátu mimo `/etc/letsencrypt/` radí ruční obnovu.
- [x] `pytest`, `ruff`, `shellcheck` zelené; verze 0.5.0; commit česky
      s `#208`; hlavička `**Stav:**` a `python3 scripts/tasks-index.py`
      ve stejném commitu. **Push jen na pokyn.**

## Výsledek

### Co vzniklo

- `DsConfig.target` (`shpd` / `legacy`, chybí = `shpd`), kontrola
  v `lookup_problems`; `lookup show` řádek `target`, `config-check` počty
  podle druhu cíle (`3 DS: 2 shpd, 1 legacy`).
- `client.py`: `LegacyClient` vedle `ShpdClient`, společný protokol
  `DeliveryClient`, sdílené `interpret_response` a `_post` (timeout
  a síťová chyba = retry; eventy `legacy_timeout`, `legacy_http_error`).
  `message_id` se ukládá jako text (starý Shipard vrací číslo, u
  `outbox` `0`).
- Worker dostává `clients` podle druhu cíle a vybírá jedním řádkem
  v `_process`. `queue.db` verze 3: `attempts.target`; `trace` a `queue
  show` u pokusu ukazují `→ legacy` / `→ shpd`, event `delivered` má pole
  `target`.
- Zpráva bez `Message-ID`: `nomid-…` jde jako `X-Idempotency-Key` jen do
  starého Shipardu (tam je povinný); vynechání pro Nový Shipard se
  přesunulo z workeru do `ShpdClient`.
- `tls.assess(..., path=)`: mimo `/etc/letsencrypt/` rada „renew the
  certificate and copy it to <cesta>, then systemctl reload postfix“.
- `deploy/lookup.example.json` se záznamem `legacy` a jen se
  syntetickými id a adresami.

### Odchylky od zadání

- Kontrakt starého Shipardu 404 nezná (neznámá schránka není chyba),
  testují se 400 / 401 / 413 / 422 / 5xx. Troubleshooting popisuje 404
  jako špatné `api_url`.
- Opakování vrací 201 s `idempotent_replay: true` (kontrakt), ne 200
  z #208 D23 — `interpret_response` beze změny logiky.

### Ověřeno na testovacím serveru (0.5.0, ruční `lookup.json`)

| Případ | Výsledek |
|---|---|
| `upgrade` z 0.4.1 | 0.5.0, `queue.db` migrována, služby běží |
| `config-check`, `lookup show` | `2 DS: 1 shpd, 1 legacy`, `target legacy`, klíč jen prefixem |
| zpráva bez schránky do starého zdroje dat | 201, `trace`: `HTTP 201 delivered → legacy`, id 1070 |
| se schránkou (`--vedeni`) | 201, id 1071 |
| Nový Shipard vedle toho | 201 `→ shpd`, `MSG-…` |
| doručená položka přepnutá na dead letter a `queue retry` | 201 `(idempotent replay)`, týž `message_id` 1070 |
| špatný klíč | dead letter `HTTP 401: unauthorized`, po vrácení klíče `queue retry` → 201 |
| `"target": "neco"` | `config-check` FAIL s cestou, exit 1; lookup-sync (nainstalovaný kód, odpověď hostingu podvržená) soubor nezapsal, `lookup_sync_failed` |
| `doctor`, certifikát mimo `/etc/letsencrypt/` (10 dní) | FAIL s radou ruční obnovy |

Poštovní klíč testovacího zdroje dat starého Shipardu se při ověření
přegeneroval (`--rotate`) a je jen v `lookup.json` testovacího serveru.
