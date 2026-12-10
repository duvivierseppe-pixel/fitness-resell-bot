# Fitness Resell Bot (Marktplaats.nl & 2dehands.be)

Een lichte Python-bot (zonder externe packages) die elk uur nieuwe fitness-advertenties op **Marktplaats.nl** en **2dehands.be** controleert, goede resell-deals herkent (op vaste richtprijs óf op **€/kg**), dubbele advertenties onthoudt in SQLite en direct een **Telegram-melding met foto en link** stuurt.

---

## Snel starten (in 5 minuten)

### Stap 1: Telegram-bot aanmaken (2 minuten)
1. Open Telegram op je telefoon of pc en zoek naar **`@BotFather`**.
2. Stuur `/newbot`, kies een naam (bijv. `Fitness Resell Bot`) en een gebruikersnaam die eindigt op `bot` (bijv. `mijn_fitness_resell_bot`).
3. Kopieer de **HTTP API token** die `@BotFather` je geeft.
4. Klik op de link van je nieuwe bot en druk op **Start** (of stuur `hoi`).
5. Haal je **Chat ID** op: open deze URL in je browser (vervang `<JOUW_TOKEN>`):
   ```text
   https://api.telegram.org/bot<JOUW_TOKEN>/getUpdates
   ```
   Zoek naar `"chat":{"id":123456789}` — dat getal is jouw `chat_id`.

### Stap 2: `config.json` invullen
Open `config.json` in Kladblok of je editor en vul in:
- `telegram.bot_token` en `telegram.chat_id`
- Optioneel je **postcode** en **straal in km** onder `platforms.marktplaats` (bijv. `"postcode": "1012AB", "distance_km": 50`) en/of `platforms.2dehands` (bijv. `"postcode": "2000", "distance_km": 50`). Laat `postcode` leeg om landelijk te zoeken.
- Pas onder `searches` de zoekwoorden, `max_price_eur` en `max_price_per_kg` aan op jouw eigen resell-marges.

### Stap 3: Testen & eerste keer vullen
Open een PowerShell-venster in deze map en draai:

```powershell
# 1. Test of je Telegram-koppeling werkt
.\run_bot.bat --test-telegram

# 2. Bekijk live welke deals de bot nu vindt (stuurt nog geen meldingen)
.\run_bot.bat --dry-run

# 3. (Aanrader) Markeer alle bestaande advertenties als 'gezien', zodat je
#    vanaf nu alleen echt NIEUWE advertenties binnenkrijgt
.\run_bot.bat --seed
```

### Stap 4: Elk uur automatisch laten draaien (Windows Taakplanner)
Draai één keer dit PowerShell-script:

```powershell
powershell -ExecutionPolicy Bypass -File .\setup_task_scheduler.ps1
```

De bot draait nu stil op de achtergrond (`pythonw.exe`, geen pop-up venster) elke 60 minuten.
- Logboek bekijken: open `bot.log`
- Ander interval (bijv. elke 30 min): `.\setup_task_scheduler.ps1 -IntervalMinutes 30`
- Taak weer verwijderen: `.\setup_task_scheduler.ps1 -Remove`

---

## Gratis 24/7 draaien in de cloud (GitHub Actions — ook als je pc uitstaat)

In deze map zit al een kant-en-klare workflow: `.github/workflows/fitness-bot.yml`.

1. Maak op [github.com](https://github.com/new) een nieuwe **Private** repository aan (bijv. `fitness-resell-bot`).
2. Upload alle bestanden uit deze map (inclusief `.github/workflows/fitness-bot.yml`, `config.example.json` en `seen_listings.db`), **maar upload `config.json` NIET** (daarin staat je geheime token).
3. Ga in je GitHub-repo naar **Settings → Secrets and variables → Actions → New repository secret** en voeg 2 secrets toe:
   - `TELEGRAM_BOT_TOKEN` → jouw bot-token van `@BotFather`
   - `TELEGRAM_CHAT_ID` → jouw Telegram `chat_id`
4. Ga naar het tabblad **Actions** → klik op **Fitness Resell Bot (Elk uur)** → klik op **Run workflow** om de eerste cloud-run te testen.
5. Vanaf dat moment draait de bot **24/7 elk uur gratis in de cloud** en bewaart automatisch `seen_listings.db` in je privé-repo. *(Tip: zet dan op je Windows-pc de lokale taak uit met `.\setup_task_scheduler.ps1 -Remove` zodat ze niet dubbel draaien.)*

*Let op:* als je in de cloud je zoekwoorden of richtprijzen wilt aanpassen, bewerk dan **`config.example.json`** in je GitHub-repo.

---

## Hoe werken de deal-regels in `config.json`?

Elke zoekopdracht onder `searches` ondersteunt:
- `query`: zoekterm op Marktplaats / 2dehands
- `max_price_eur`: maximale prijs om als deal door te sturen
- `min_price_eur`: minimale prijs (filtert €1-lokadvertenties en kleine accessoires weg)
- `max_price_per_kg` + `min_weight_kg`: rekent automatisch het gewicht uit titels/beschrijvingen (zoals `2x20 kg`, `4 x 5 kg`, `totaal 80 kg`, `paar 15 kg`) en meldt alleen wanneer `prijs / kg <= max_price_per_kg`
- `must_include_any` / `must_include_all`: verplichte woorden
- `exclude_keywords`: extra woorden om uit te sluiten (bovenop `global_filters.exclude_keywords`)
- `exclude_commercial`: slaat zakelijke/Admarkt-advertenties over (`true` aanbevolen voor reselling)

---

## En Facebook Marketplace?

Facebook Marketplace heeft geen openbare API, vereist een ingelogd account en blokkeert geautomatiseerde bots/scrapers actief (met CAPTCHA's en kans op een account-ban). Deze bot doet daarom bewust alleen **Marktplaats.nl** en **2dehands.be**.

**Praktische tip voor Facebook Marketplace:**
Gebruik in de Facebook-app de ingebouwde functie **Zoekopdracht opslaan / Meldingen aanzetten** op specifieke termen zoals `Concept2`, `Bowflex`, `power rack` en `halterschijven` binnen jouw straal. Zo pak je Facebook veilig mee zonder risico voor je account.
