# Mealie Plánovač (Jedálniček, Špajza & Online nákup)

Lokálny projekt pre automatizáciu 8-dňového jedálnička v **Mealie** (`https://kucharka.tyvymysli.eu`), virtuálnej špajze (s napojením na **Home Assistant**) a automatického naklikávania nákupu v **Tesco Online** (`potravinydomov.itesco.sk`).

## Štruktúra projektu
- `.env` — lokálny Mealie API token a URL (nikdy necommitovať do Gitu)
- `config/mealplan_rules.json` — pravidlá plánovania (8 dní, 2-dňové bloky, 3 porcie/deň, utorok office 1 porcia raňajky+obed, `ALT:` politika)
- `config/pantry.json` — špajzový filter (vždy ignorované základy + trvanlivé suroviny na kontrolu zásob)
- `data/tesco_map.json` — mapovanie surovín a ručných položiek na obľúbené Tesco produkty + veľkosti balení
- `data/inventory.json` — virtuálna špajza (odhad zásob potravín + cykly spotrebného tovaru domácnosti)
- `src/mealie_client.py` — čistý Python 3.12 klient pre Mealie REST API (bez externých balíkov)
- `src/planner.py` — generátor návrhu 8-dňového plánu a zápis do Mealie + `Mealie Tesco Nákup`

## Príkazy (Fáza 1)
```powershell
# 1. Test pripojenia na Mealie API
python src/mealie_client.py --test

# 2. Vygenerovať návrh 8-dňového plánu (uloží sa do data/draft_plan.json)
python src/planner.py --propose --start 2026-12-15

# 3. Po schválení zapísať plán do Mealie a pridať suroviny do nákupného zoznamu
python src/planner.py --apply --push-shopping
```
