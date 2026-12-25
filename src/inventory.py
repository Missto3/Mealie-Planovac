"""
Virtuálna špajza a sledovanie cyklov spotrebného tovaru (Fáza 2).

Ukladá stav do data/inventory.json:
- pantry_stock: odhadované množstvá trvanlivých potravín (g / ml / ks)
- household_cycles: dátumy nákupov spotrebného tovaru (Domestos, servítky, toaletný papier...)
  s výpočtom priemerného cyklu a upozornením, keď niečo pravdepodobne dochádza.

Vie tiež vyexportovať prehľadný JSON pre Home Assistant (www/spajza_zasoby.json).
"""

from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from mealie_client import MealieClient, PROJECT_ROOT

INVENTORY_PATH = PROJECT_ROOT / "data" / "inventory.json"
PANTRY_CFG_PATH = PROJECT_ROOT / "config" / "pantry.json"
HA_LOCAL_EXPORT_PATH = PROJECT_ROOT / "data" / "ha_spajza_zasoby.json"
HA_SMB_WWW_PATH = Path(r"\\192.168.100.100\config\www\spajza_zasoby.json")

NAME_ALIASES: dict[str, str] = {
    "jarna cibul ka": "jarna cibulka",
    "pasirovane paradajky": "rajcinova passata",
    "passata": "rajcinova passata",
    "kecup": "kecup",
    "kečup": "kecup",
}

UNIT_ALIASES: dict[str, str] = {
    "gram": "g",
    "gramov": "g",
    "gramy": "g",
    "g": "g",
    "kilogram": "kg",
    "kg": "kg",
    "mililiter": "ml",
    "mililitre": "ml",
    "mililitrov": "ml",
    "ml": "ml",
    "liter": "l",
    "litre": "l",
    "l": "l",
    "kus": "ks",
    "kusy": "ks",
    "kusov": "ks",
    "ks": "ks",
}


def normalize_key(text: str) -> str:
    cleaned = " ".join((text or "").strip().lower().split())
    no_diacritics = "".join(
        ch for ch in unicodedata.normalize("NFD", cleaned) if unicodedata.category(ch) != "Mn"
    )
    return NAME_ALIASES.get(no_diacritics, no_diacritics)


def normalize_unit(unit: str | None) -> str:
    if not unit:
        return "ks"
    u = normalize_key(unit)
    return UNIT_ALIASES.get(u, u)


def to_base_unit(quantity: float, unit: str | None) -> tuple[float, str]:
    u = normalize_unit(unit)
    if u == "kg":
        return quantity * 1000.0, "g"
    if u == "l":
        return quantity * 1000.0, "ml"
    return quantity, u


def load_inventory() -> dict[str, Any]:
    if not INVENTORY_PATH.exists():
        return {
            "description": "Virtuálna špajza: odhadovaný stav trvanlivých surovín + história nákupných cyklov.",
            "updated_at": None,
            "pantry_stock": {},
            "household_cycles": {},
        }
    return json.loads(INVENTORY_PATH.read_text(encoding="utf-8"))


def save_inventory(inv: dict[str, Any]) -> None:
    inv["updated_at"] = datetime.now().isoformat(timespec="seconds")
    INVENTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    INVENTORY_PATH.write_text(json.dumps(inv, ensure_ascii=False, indent=2), encoding="utf-8")


def estimate_shelf_life_days(name_or_key: str) -> int | None:
    """
    Odhadne trvanlivosť v dňoch od nákupu pre čerstvé potraviny.
    Pre trvanlivé / mrazené / konzervy vracia None (bez krátkej expirácie).
    """
    k = normalize_key(name_or_key)
    if not k:
        return None
    # Mrazené, konzervy a trvanlivé základy -> bez krátkej expirácie
    long_life_tokens = (
        "mrazen", "konzerv", "naleve", "zavar", "kysle uhorky", "uhorky 6-9",
        "ryza", "cestovin", "spaget", "muka", "olej", "kecup", "horcic",
        "sweet chilli", "whey", "kesu", "sosovic", "fazul", "tuniak",
        "caj", "broskyn", "ananas", "mlieko", "vajc", "maslo", "puding",
        "tortilla", "karfiol", "kukuric", "hrasok",
    )
    if any(t in k for t in long_life_tokens):
        return None

    # Čerstvé mäso a ryby: max 3 dni
    if any(t in k for t in ("kuracie", "morcacie", "hovadz", "steak", "losos", "mlete")):
        return 3
    # Čerstvé pečivo: 2 dni
    if any(t in k for t in ("kaiserka", "kajzerka", "kornbageta", "bageta", "rozok")):
        return 2
    # Šunka: 5 dní
    if "sunka" in k:
        return 5
    # Toastový chlieb: 6 dní
    if any(t in k for t in ("toustovy", "toastovy", "chlieb")):
        return 6
    # Listová zelenina / citlivé ovocie: 4 dni
    if any(t in k for t in ("salat", "spenat", "rukola", "banan", "uhorka")):
        return 4
    # Ostatná čerstvá zelenina/ovocie: 6 dní
    if any(t in k for t in ("kapusta", "paradajk", "hrusk", "kiwi")):
        return 6
    # Cibuľa a cesnak: 30 dní
    if any(t in k for t in ("cibul", "cesnak")):
        return 30
    # Koreňová zelenina / jablká: 14 dní
    if any(t in k for t in ("jablk", "repa", "cvikla")):
        return 14
    # Čerstvé mliečne / tofu / nátierky: 7 dní
    if any(t in k for t in ("jogurt", "cottage", "tvaroh", "mozzarella", "feta", "syr", "leerdammer", "natierk", "tofu", "bolonsk")):
        return 7
    return None


def set_pantry_stock(
    inv: dict[str, Any],
    display_name: str,
    quantity: float,
    unit: str,
    low_threshold: float | None = None,
    daily_consumption: int | None = None,
    expires_at: str | None = None,
    frozen: bool | None = None,
) -> dict[str, Any]:
    key = normalize_key(display_name)
    qty_base, unit_base = to_base_unit(quantity, unit)
    existing = inv.setdefault("pantry_stock", {}).get(key, {})
    threshold = low_threshold
    if threshold is None:
        threshold = existing.get("low_threshold")
    if threshold is None:
        threshold = 200 if unit_base in ("g", "ml") else 1

    daily = daily_consumption if daily_consumption is not None else existing.get("daily_consumption")
    exp = expires_at if expires_at is not None else existing.get("expires_at")
    is_frozen = frozen if frozen is not None else existing.get("frozen", False)

    entry: dict[str, Any] = {
        "name": existing.get("name") or display_name.strip(),
        "quantity": int(round(max(0.0, qty_base))),
        "unit": unit_base,
        "low_threshold": int(round(float(threshold))),
        "last_updated": date.today().isoformat(),
    }
    if daily and int(daily) > 0:
        entry["daily_consumption"] = int(daily)
        entry["last_daily_deducted"] = existing.get("last_daily_deducted") or date.today().isoformat()
    if exp and entry["quantity"] > 0:
        entry["expires_at"] = exp
    if is_frozen and entry["quantity"] > 0:
        entry["frozen"] = True
    inv["pantry_stock"][key] = entry
    return entry


def freeze_pantry_item(
    inv: dict[str, Any],
    name_or_key: str,
    amount: float | None = None,
    consume_rest: bool = True,
) -> dict[str, Any] | None:
    """
    Označí položku (alebo jej časť) v špajzi ako zamrazenú a predĺži trvanlivosť o 60 dní.
    - Ak amount nie je zadané alebo pokrýva celé množstvo: zamrazí celú položku.
    - Ak je amount < current_qty a consume_rest=True: pôvodnú položku upraví na `amount` a zamrazí (zvyšok je použitý/minutý).
    - Ak je amount < current_qty a consume_rest=False: odčíta `amount` z pôvodnej (ostane čerstvá) a vytvorí/pripočíta `<názov> (mrazené)`.
    """
    stock = inv.setdefault("pantry_stock", {})
    key = normalize_key(name_or_key)
    item = stock.get(key)
    if not item:
        return None

    current_qty = int(round(float(item.get("quantity", 0))))
    freeze_qty = current_qty if amount is None else int(round(max(0.0, float(amount))))
    if freeze_qty <= 0:
        return None

    exp_60 = (date.today() + timedelta(days=60)).isoformat()
    today_iso = date.today().isoformat()

    if freeze_qty >= current_qty or consume_rest:
        item["quantity"] = min(freeze_qty, current_qty) if amount is not None else current_qty
        item["frozen"] = True
        item["expires_at"] = exp_60
        item["last_updated"] = today_iso
        return item

    # Rozdelenie položky: časť ostane čerstvá, časť ide ako "<Názov> (mrazené)"
    item["quantity"] = max(0, current_qty - freeze_qty)
    item["last_updated"] = today_iso

    base_name = item["name"].replace(" (mrazené)", "").strip()
    frozen_name = f"{base_name} (mrazené)"
    frozen_key = normalize_key(frozen_name)
    existing_frozen = stock.get(frozen_key)
    new_frozen_qty = freeze_qty + (
        int(round(float(existing_frozen.get("quantity", 0))))
        if existing_frozen and existing_frozen.get("unit") == item.get("unit")
        else 0
    )
    frozen_entry = set_pantry_stock(
        inv,
        frozen_name,
        new_frozen_qty,
        item["unit"],
        low_threshold=0,
        expires_at=exp_60,
        frozen=True,
    )
    return frozen_entry


def apply_daily_consumption(inv: dict[str, Any]) -> bool:
    """Automaticky odráta dennú spotrebu (napr. mlieko 200 ml/deň do kávy)."""
    today = date.today()
    changed = False
    for item in inv.get("pantry_stock", {}).values():
        daily = int(item.get("daily_consumption") or 0)
        if daily <= 0:
            continue
        last_str = item.get("last_daily_deducted") or item.get("last_updated") or today.isoformat()
        days_elapsed = (today - date.fromisoformat(last_str)).days
        if days_elapsed > 0:
            item["quantity"] = max(0, int(round(float(item.get("quantity", 0)))) - daily * days_elapsed)
            item["last_daily_deducted"] = today.isoformat()
            item["last_updated"] = today.isoformat()
            changed = True
    return changed


def add_pantry_purchase(
    inv: dict[str, Any],
    display_name: str,
    quantity: float,
    unit: str,
    low_threshold: float | None = None,
    expires_at: str | None = None,
) -> dict[str, Any]:
    key = normalize_key(display_name)
    qty_base, unit_base = to_base_unit(quantity, unit)
    existing = inv.setdefault("pantry_stock", {}).get(key)
    if existing and existing.get("unit") == unit_base:
        new_qty = float(existing.get("quantity", 0.0)) + qty_base
        return set_pantry_stock(
            inv,
            existing["name"],
            new_qty,
            unit_base,
            low_threshold,
            expires_at=expires_at,
            frozen=False if expires_at else None,
        )
    return set_pantry_stock(
        inv,
        display_name,
        qty_base,
        unit_base,
        low_threshold,
        expires_at=expires_at,
        frozen=False,
    )


def record_household_purchase(
    inv: dict[str, Any],
    display_name: str,
    purchase_date: str | None = None,
    default_interval_days: int | None = None,
) -> dict[str, Any]:
    key = normalize_key(display_name)
    p_date = purchase_date or date.today().isoformat()
    cycles = inv.setdefault("household_cycles", {})
    entry = cycles.get(
        key,
        {
            "name": display_name.strip(),
            "purchases": [],
            "avg_interval_days": default_interval_days,
        },
    )
    if p_date not in entry["purchases"]:
        entry["purchases"].append(p_date)
        entry["purchases"].sort()

    # Ak máme aspoň 2 nákupy, vypočítaj priemerný interval v dňoch
    if len(entry["purchases"]) >= 2:
        dates = [date.fromisoformat(d) for d in entry["purchases"]]
        diffs = [(dates[i] - dates[i - 1]).days for i in range(1, len(dates))]
        valid_diffs = [d for d in diffs if d > 0]
        if valid_diffs:
            entry["avg_interval_days"] = round(sum(valid_diffs) / len(valid_diffs), 1)
    elif default_interval_days is not None:
        entry["avg_interval_days"] = float(default_interval_days)

    entry["last_purchased"] = entry["purchases"][-1]
    cycles[key] = entry
    return entry


def deduct_plan_from_inventory(
    client: MealieClient,
    inv: dict[str, Any],
    draft_path: Path,
) -> list[dict[str, Any]]:
    """
    Prejde bloky v draft_plan.json, stiahne suroviny receptov z Mealie,
    vynásobí shopping_scale_factor a odráta ich zo sledovaných zásob v pantry_stock.
    """
    draft = json.loads(draft_path.read_text(encoding="utf-8"))
    pantry_stock = inv.setdefault("pantry_stock", {})
    deductions: list[dict[str, Any]] = []

    recipe_cache: dict[str, dict[str, Any]] = {}
    for block in draft.get("blocks", []):
        slug_or_id = block.get("recipe_slug") or block.get("recipe_id")
        scale = float(block.get("shopping_scale_factor", 1.0))
        if not slug_or_id or scale <= 0:
            continue
        if slug_or_id not in recipe_cache:
            recipe_cache[slug_or_id] = client.get_recipe(slug_or_id)
        recipe = recipe_cache[slug_or_id]

        for ing in recipe.get("recipeIngredient") or []:
            food = ing.get("food") or {}
            food_name = food.get("name")
            if not food_name:
                continue
            key = normalize_key(food_name)
            if key not in pantry_stock:
                continue

            qty = float(ing.get("quantity") or 0.0) * scale
            unit_obj = ing.get("unit") or {}
            unit_name = unit_obj.get("name") or unit_obj.get("abbreviation") or "ks"
            qty_base, unit_base = to_base_unit(qty, unit_name)

            stock_item = pantry_stock[key]
            if stock_item.get("unit") != unit_base:
                continue

            before = int(round(float(stock_item.get("quantity", 0))))
            after = max(0, int(round(before - qty_base)))
            stock_item["quantity"] = after
            stock_item["last_updated"] = date.today().isoformat()
            deductions.append(
                {
                    "name": stock_item["name"],
                    "deducted": int(round(qty_base)),
                    "unit": unit_base,
                    "before": before,
                    "after": after,
                }
            )
    return deductions


def build_ha_payload(inv: dict[str, Any]) -> dict[str, Any]:
    today = date.today()
    low_stock: list[dict[str, Any]] = []
    ok_stock: list[dict[str, Any]] = []
    expiring_soon: list[dict[str, Any]] = []
    household_due: list[dict[str, Any]] = []
    household_ok: list[dict[str, Any]] = []

    for _, item in sorted(inv.get("pantry_stock", {}).items(), key=lambda kv: kv[1]["name"]):
        qty = int(round(float(item.get("quantity", 0))))
        low = int(round(float(item.get("low_threshold", 0))))
        record: dict[str, Any] = {
            "name": item["name"],
            "quantity": qty,
            "unit": item["unit"],
            "low_threshold": low,
        }
        if item.get("daily_consumption"):
            record["daily_consumption"] = int(item["daily_consumption"])
        if item.get("frozen"):
            record["frozen"] = True
        exp_str = item.get("expires_at")
        if exp_str and qty > 0:
            try:
                days_left = (date.fromisoformat(exp_str) - today).days
                record["expires_at"] = exp_str
                record["days_left"] = days_left
                if days_left <= 2 and not item.get("frozen"):
                    expiring_soon.append(record)
            except ValueError:
                pass
        if low > 0 and qty <= low:
            low_stock.append(record)
        elif qty > 0 or low > 0:
            ok_stock.append(record)

    expiring_soon.sort(key=lambda r: (r.get("days_left", 999), r["name"]))
    ok_stock.sort(key=lambda r: (r.get("days_left", 999), r["name"]))

    for _, item in sorted(inv.get("household_cycles", {}).items(), key=lambda kv: kv[1]["name"]):
        last_str = item.get("last_purchased")
        avg = item.get("avg_interval_days")
        if not last_str:
            continue
        days_since = (today - date.fromisoformat(last_str)).days
        rec = {
            "name": item["name"],
            "last_purchased": last_str,
            "days_since": days_since,
            "avg_interval_days": avg,
        }
        if avg and days_since >= float(avg) * 0.85:
            household_due.append(rec)
        else:
            household_ok.append(rec)

    attention_count = len(low_stock) + len(expiring_soon) + len(household_due)
    return {
        "updated_at": inv.get("updated_at") or datetime.now().isoformat(timespec="seconds"),
        "attention_count": attention_count,
        "expiring_soon": expiring_soon,
        "low_stock": low_stock,
        "ok_stock": ok_stock,
        "household_due": household_due,
        "household_ok": household_ok,
    }


def export_for_ha(inv: dict[str, Any], write_smb: bool = True) -> dict[str, Any]:
    payload = build_ha_payload(inv)
    text = json.dumps(payload, ensure_ascii=False, indent=2)

    HA_LOCAL_EXPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    HA_LOCAL_EXPORT_PATH.write_text(text, encoding="utf-8")

    smb_ok = False
    if write_smb:
        try:
            HA_SMB_WWW_PATH.parent.mkdir(parents=True, exist_ok=True)
            HA_SMB_WWW_PATH.write_text(text, encoding="utf-8")
            smb_ok = True
        except OSError as exc:
            print(f"[INFO] Nepodarilo sa zapísať priamo na HA SMB ({HA_SMB_WWW_PATH}): {exc}")

    print(f"Export pre HA uložený lokálne: {HA_LOCAL_EXPORT_PATH}")
    if smb_ok:
        print(f"Export pre HA nahraný aj na server: {HA_SMB_WWW_PATH}")
    return payload


def print_status(inv: dict[str, Any]) -> None:
    payload = build_ha_payload(inv)
    print(f"\n=== Virtuálna špajza (aktualizované: {payload['updated_at']}) ===")
    print(f"Položky vyžadujúce pozornosť: {payload['attention_count']}\n")

    print("🔴 Dochádza / Nízky stav:")
    if not payload["low_stock"]:
        print("  (žiadne)")
    for item in payload["low_stock"]:
        print(f"  - {item['name']}: {item['quantity']:g} {item['unit']} (limit {item['low_threshold']:g} {item['unit']})")

    print("\n🟢 Skladom:")
    if not payload["ok_stock"]:
        print("  (zatiaľ prázdne — doplň napr. cez --set-stock alebo po prvom nákupe)")
    for item in payload["ok_stock"]:
        print(f"  - {item['name']}: {item['quantity']:g} {item['unit']}")

    print("\n🧻 Spotrebný tovar (skontrolovať):")
    if not payload["household_due"]:
        print("  (žiadne na hranici cyklu)")
    for item in payload["household_due"]:
        print(f"  - {item['name']}: kúpené pred {item['days_since']} dňami (cyklus ~{item['avg_interval_days']} dní)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Virtuálna špajza a cykly domácnosti")
    parser.add_argument("--status", action="store_true", help="Zobrazí stav zásob")
    parser.add_argument("--set-stock", nargs=3, metavar=("NAZOV", "MNOZSTVO", "JEDNOTKA"), help="Nastaví presný stav zásoby")
    parser.add_argument("--low", type=float, default=None, help="Voliteľný limit nízkeho stavu pre --set-stock")
    parser.add_argument("--add-purchase", nargs=3, metavar=("NAZOV", "MNOZSTVO", "JEDNOTKA"), help="Pripočíta kúpené balenie do zásob")
    parser.add_argument("--record-household", type=str, default=None, help="Zaznamená nákup spotrebného tovaru (napr. 'Koleso servítok')")
    parser.add_argument("--interval", type=int, default=None, help="Voliteľný predvolený cyklus v dňoch pre --record-household")
    parser.add_argument("--deduct-plan", type=str, nargs="?", const=str(PROJECT_ROOT / "data" / "draft_plan.json"), help="Odráta suroviny z plánu")
    parser.add_argument("--export-ha", action="store_true", help="Vyexportuje stav zásob pre Home Assistant")
    args = parser.parse_args()

    inv = load_inventory()
    changed = apply_daily_consumption(inv)

    if args.set_stock:
        name, qty, unit = args.set_stock
        entry = set_pantry_stock(inv, name, float(qty), unit, low_threshold=args.low)
        print(f"Nastavené: {entry['name']} = {entry['quantity']:g} {entry['unit']} (limit {entry['low_threshold']:g})")
        changed = True

    if args.add_purchase:
        name, qty, unit = args.add_purchase
        entry = add_pantry_purchase(inv, name, float(qty), unit, low_threshold=args.low)
        print(f"Pripočítané: {entry['name']} -> teraz {entry['quantity']:g} {entry['unit']}")
        changed = True

    if args.record_household:
        entry = record_household_purchase(inv, args.record_household, default_interval_days=args.interval)
        print(f"Zaznamenaný nákup: {entry['name']} (posledný: {entry['last_purchased']}, cyklus: {entry['avg_interval_days']} dní)")
        changed = True

    if args.deduct_plan:
        client = MealieClient()
        deductions = deduct_plan_from_inventory(client, inv, Path(args.deduct_plan))
        print(f"Odrátaných položiek zo špajze: {len(deductions)}")
        for d in deductions:
            print(f"  - {d['name']}: -{d['deducted']:g} {d['unit']} ({d['before']:g} -> {d['after']:g})")
        changed = True

    if changed:
        save_inventory(inv)

    if args.export_ha or changed:
        export_for_ha(inv, write_smb=True)

    if args.status or not (changed or args.export_ha):
        print_status(inv)

    return 0


if __name__ == "__main__":
    sys.exit(main())
