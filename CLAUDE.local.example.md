# CLAUDE.local.md — můj stroj

<!--
Šablona osobního souboru. Zkopíruj na CLAUDE.local.md (je v .gitignore)
a vyplň. Drž ho krátký — Claude Code ho čte na začátku každé session.
Do commitovaných souborů adresy strojů ani id zdrojů dat nepatří.
-->

## Testovací server

Na něm Claude Code ověřuje instalaci, upgrade, Postfix a `shpd-mail`
(„Hotovo když“ v tascích) — bez ptaní.

- Adresa: `<IP nebo jméno>`, přístup `ssh <uživatel>@<adresa>`
  (přihlášení klíčem, `sudo` bez hesla).
- Router je nainstalovaný z klonu v `/opt/shipard-mail-router/src`.
  Novou verzi tam dostaneš z tohoto checkoutu (git remote / bundle) a
  `sudo shpd-mail upgrade`, nebo čistou instalací podle `README.md`.
- Testovací zprávu pošle `deploy/test-mail.sh <příjemce>` přímo na serveru.

## Zdroj dat pro zkoušky doručení

- `<ds-id>` na vývojovém serveru (`<project_id>` v MCP mostu, kde je
  pracovní repo hlavní aplikace) — třída dat `free`, doručení je zápis do
  něj. Jiný zdroj dat nepoužívej.
- Adresa pro testovací zprávy: `<ds-id>@<doména z lookup.json>`;
  `api_url` a token má `lookup.json` na testovacím serveru
  (`sudo shpd-mail lookup show <adresa>`).
- Nový token: `shpd-ds mail-router-setup --force` v adresáři zdroje dat na
  vývojovém serveru, pak ho vlož do `lookup.json` testovacího serveru.
