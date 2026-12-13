# Filmsamling

En selvhostet filmdatabase til en fysisk film­samling (DVD, Blu-ray, 4K UHD) – kører i én Docker-container på en Synology NAS og bruges fra telefonen som web-app.

Bygget til en privat samling på ca. 720 film. Koden er offentlig til inspiration; der følger ingen data, nøgler eller adgangskoder med.

## Funktioner

| Område | Hvad den kan |
| --- | --- |
| **Har jeg den?** | Scan stregkoden i butikken (live kamera over https, ellers foto) eller skriv titlen. Viser om filmen er i samlingen, bestilt, på ønskelisten, solgt – også film inde i samlebokse. |
| **Samling** | Søg i titel, instruktør og skuespillere. Filtrér på format, genre, udgiver (⭐ specialudgivere som Arrow, Criterion, Vinegar Syndrome), placering og set/ikke set. |
| **Film-detaljer** | Cover, instruktør, top 10 skuespillere, beskrivelse, IMDb-link. Forkerte TMDB-match rettes ved selv at vælge det rigtige; eget cover kan uploades. |
| **Bokse** | Hver film i en samleboks registreres for sig med egen info og "set"-markering. |
| **Lister** | Bestilt, Ønskeliste, Opgradér (film der findes i bedre format) og Salg/Solgt. |
| **Priser** | Prisforslag ud fra format, udgiver og stand, eBay-brugtpriser fra hele verden (median), DBA-søgning. Ønskeliste-tilbud fra eBay med "præcis udgave" (EAN) og forslag til andre udgaver. |
| **Samlingens værdi** | Skøn over hele samlingen + CSV til forsikringen. |
| **4K-radar** | Ugentlig søgning efter nye 4K-udgaver af film på opgraderingslisten, med ntfy-besked. |
| **Hyldeplacering** | Scan filmene ind på en hylde én efter én. |
| **Humør-søgning** | "Noget uhyggeligt fra 80'erne" – AI (Claude) vælger fra din egen samling. |
| **Salgsside** | Film til salg vises automatisk på en offentlig side (separat repo: `bndr-project`) med kurv, DAO-fragt efter vægt, MobilePay eller afhentning, ordreside med forløb og mails til kunden. Ordrerne styres fra appen. |
| **"Jeg søger"** | Ønskelisten (uden maks-priser) vises på salgssiden, så folk kan tilbyde film. |
| **Import** | Fra My Movies (CSV) og formater fra Blu-ray.com-eksport. |

## Teknik

- **Python/Flask + SQLite** i én container (`app.py`, `static/index.html`). Hele databasen er én fil: `data/film.db`.
- **TMDB** til filmdata, **eBay Browse API** til priser, **Anthropic API** til humør-søgning (valgfri), **ntfy** til beskeder (valgfri).
- **Tailscale** giver https-adgang fra dine egne enheder. Appen lytter kun på `127.0.0.1` – den er ikke åben på hjemmenetværket eller internettet.
- **Salgssiden** ligger på Netlify. NAS'en sender selv listen derop og henter ordrer – der kommer aldrig trafik udefra ind til NAS'en.

```
Telefon ──Tailscale (https)──▶ NAS: Docker · Flask · SQLite
                                  │ henter/sender (udgående)
                                  ▼
          Kunder ──https──▶ Netlify: salgsside + funktion + Blobs
```

## Installation på Synology

1. Hent en gratis **TMDB-nøgle**: themoviedb.org → Indstillinger → API.
2. Læg filerne i `docker/filmdatabase` på NAS'en.
3. Kopiér `.env.example` til `.env` og udfyld `TMDB_API_KEY`.
4. **Container Manager** → Projekt → Opret → sti `docker/filmdatabase` → brug eksisterende `docker-compose.yml`.
5. Installér **Tailscale** på NAS'en og dine enheder (samme konto), og kør på NAS'en (fx som opgave ved opstart i DSM Opgavestyring, som root):
   ```
   /var/packages/Tailscale/target/bin/tailscale serve --bg 8090
   ```
6. Åbn `https://<nas-navn>.<tailnet>.ts.net` på telefonen → Del → **Føj til hjemmeskærm**.

eBay-nøgler, AI-nøgle, ntfy-emne, salgsside og mail (SMTP) sættes op under ⚙️ i appen og gemmes i `data/` – aldrig i koden.

### Opdatering

Udskift `app.py` og `static/`. Ændringer i `static/` slår igennem ved genindlæsning; ændringer i `app.py` kræver **Stop → Start** af projektet; ændringer i `docker-compose.yml` kræver **Byg**. Databasen opgraderer selv nye felter.

### Kør lokalt

```bash
pip3 install flask
TMDB_API_KEY=din-nøgle python3 app.py     # http://localhost:8080
```

## Sikkerhed og privatliv

- Ingen nøgler i koden: alt ligger i `.env` og `data/*.json` (begge i `.gitignore`).
- Appen er kun tilgængelig via Tailscale; valgfri adgangskode med `APP_PASSWORD`.
- Salgssiden: privatlivsside, ordrer og tilbud slettes efter 6 måneder, ingen cookies, begrænsning mod falske ordrer, streng Content-Security-Policy, nøglen mellem NAS og hjemmeside kan skiftes fra appen.
- Tag backup af `data/` (fx Btrfs-snapshots + Hyper Backup). Husk at backups med kundedata også skal slettes efter 6 måneder.

## Licenser

Stregkodelæseren bruger [ZXing](https://github.com/zxing-js/library) (Apache 2.0, se `static/vendor/zxing-LICENSE`). Filmdata fra [TMDB](https://www.themoviedb.org) – dette produkt bruger TMDB's API, men er ikke godkendt eller certificeret af TMDB.
