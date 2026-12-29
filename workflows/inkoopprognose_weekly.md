# Workflow: Wekelijkse 13-weken inkoop- en cashflowprognose (maandag)

## Doel
Elke maandag een bijgestelde prognose van inkoopontvangsten en leveranciersbetalingen voor de komende 13 weken,
gekalibreerd op de werkelijke verkopen per week. Input voor de 13-weken cashflowforecast van Pieter.

## Output
- `output/inkoopprognose/Inkoopprognose_13wk_JJJJ-Www.xlsx` (eerste tab **Cashflow 13 weken** is de input voor Pieter)
- `output/inkoopprognose/Samenvatting_JJJJ-Www.md` (korte samenvatting, ook voor het bericht)
- `data/inkoopprognose/state/snapshots/JJJJ-Www.json` (basis voor de vergelijking volgende week)
- Bijgewerkte state: `data/inkoopprognose/state/inbound_lines.json`, `inbounds_history.json`, `data/inkoopprognose/static/moq.json`

## Voorbereiding
```bash
git fetch origin claude/laughing-ritchie-d5wlyc && git checkout claude/laughing-ritchie-d5wlyc && git pull --ff-only origin claude/laughing-ritchie-d5wlyc
pip install -q openpyxl
```
Tools: `mcp__BreinXC__bedrijfsdata`, `monta_product_stock`, `monta_inbound_forecasts_by_sku`, `monta_product_get`, `monta_inbounds`
(schema's laden met ToolSearch `select:<naam>`).

## Stappen

### 1. Plan
```bash
python tools/inkoopprognose/weekly.py plan
```
Bepaalt de run-maandag (maandag van deze week) en schrijft `.tmp/inkoopprognose/q1.sql`, `q2.sql`, `q3.sql`.

### 2. Verkoopdata (ClickHouse)
Voer de drie queries (letterlijk uit de .sql-bestanden) uit met `mcp__BreinXC__bedrijfsdata`, `maxRows` 50000.
De antwoorden zijn te groot voor de chat en worden door de harness opgeslagen in een `tool-results/*.txt`-bestand (een JSON-lijst).
Kopieer dat bestand naar `.tmp/inkoopprognose/raw/q1.json`, `q2.json`, `q3.json`. Komt een antwoord wel inline terug,
schrijf het dan met een Python-script naar het bestand (niet met de hand overtypen).

### 3. Voorraad Monta
```bash
python tools/inkoopprognose/weekly.py prep-stock
```
Maakt `stock_in_00.json …` (max. 100 codes per batch). Laat subagents (3–4 parallel, elk een paar batches) per batch
`monta_product_stock` aanroepen met de volledige lijst en wegschrijven als `stock_out_XX.json`:
```
{ "<code uit de inputlijst>": [found, row.sku, row.available, row.inboundForecasted, row.supplier, row.inTransit] }
```
Niet gevonden: `[false, null, null, null, null, null]`. Daarna:
```bash
python tools/inkoopprognose/weekly.py ingest-stock
```
Stopt als >5% van de codes ontbreekt: haal die batches opnieuw op.

### 4. Inbound-aanmeldingen, productdata en ontvangsten
```bash
python tools/inkoopprognose/weekly.py prep-monta
```
Drie soorten subagent-werk (parallel):

a. **Aanmeldingen** (`inb_in_XX.json`, Monta-SKU's waarvan de aanmelding veranderd is): per SKU
`monta_inbound_forecasts_by_sku` → `inb_out_XX.json`:
```
{ "<monta-sku>": [[ "JJJJ-MM-DD" (DeliveryDate van de groep), Quantity, QuantityReceived, Approved (true/false) ], ...] }
```
Eén regel per inbound-forecastregel voor die SKU. Geen aanmeldingen: lege lijst `[]`.

b. **Productdata** (`prod_in_XX.json`, nieuwe SKU's zonder MOQ): per SKU `monta_product_get` → `prod_out_XX.json`:
```
{ "<monta-sku>": [PurchaseStepQty, MinimumStock, LeadTime, PurchasePrice, SupplierCode, SoldPerWeekAverage, MaximumStock] }
```

c. **Ontvangsten**: `monta_inbounds` vanaf het `sinceid` dat prep-monta toont, pagina na pagina (sinceid = hoogste Id
van de vorige pagina) tot een lege pagina. Per rij `[Id, Sku, Quantity, Created, Type, ref, supplier]`
(ref = InboundForecastReference of InboundReference; supplier = InboundSupplier.Code of InboundForecastSupplier.Code)
→ `.tmp/inkoopprognose/inbounds_new.json` (lijst, ontdubbeld, gesorteerd op Id).

```bash
python tools/inkoopprognose/weekly.py ingest-monta
```

### 5. Bouwen
```bash
python tools/inkoopprognose/weekly.py build --recalc
```
Controleer in de uitvoer: geen formulefouten, de waarschuwingen in de samenvatting, en of de totalen plausibel zijn
t.o.v. de vorige run (kolom "Verschil t.o.v. vorige run"). Bij een afwijking >25% in de totale betalingen: zoek de
oorzaak (tab **Realisatie & bijsturing**) en noem die in het bericht.

### 6. Vastleggen en melden
```bash
git add output/inkoopprognose data/inkoopprognose && git commit -m "Inkoopprognose 13 weken JJJJ-Www" && git push -u origin claude/laughing-ritchie-d5wlyc
```
Meld in het eindbericht: totale betalingen komende 13 weken (excl. en incl. btw), de 3 grootste weken, verschil met
vorige run en de reden, waarschuwingen. Plak de samenvatting.

## Rekenregels (kort)
- **Vraag** per SKU = verkoop dezelfde week vorig jaar (3-weeks gemiddelde) × levenscyclusfactor × trendfactor.
- **Trendfactor** per categorie = 1 + 50% × (index laatste 4 weken t.o.v. dezelfde 4 weken vorig jaar − 1), begrensd 0,8–1,2.
  Zo stuurt de werkelijke verkoop de prognose elke week bij, zonder op één week te overreageren.
- **ABC-XYZ**: CZ wordt niet ingekocht (alleen op klantorder), C-X/Y op steady state, A/B gesimuleerd met MOQ/bestelstap.
- **Pre-ordermerken** (Kamado Joe, Fyron, Monolith, Napoleon, Ofyr): geen aanvulling bovenop de pre-orders; tekort wordt als signaal getoond.
- **Betalingen**: per leverancier volgens `config.json` → `terms`; ook voor goederen die al ontvangen zijn (laatste 150 dagen).

## Onderhoud
- Betaaltermijnen, beleid per klasse, trendgevoeligheid: `data/inkoopprognose/config.json`.
- Nieuwe pre-orders: toevoegen aan `data/inkoopprognose/static/preorders.json` (velden bron, ref, lev, datum, sku, naam, q, p).
- Bekende beperkingen: crediteuren van vóór 17-11-2026 ontbreken (Monta-historie begint daar); winkelvoorraad
  (Colleqtive) en franco-minima zitten er niet in; Monta-aanmeldingen zijn vaak nog niet goedgekeurd.
