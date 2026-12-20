"""
Príprava nákupného zoznamu z Mealie pre Tesco Online (Fáza 2 -> vstup pre Fázu 3).

Čo robí:
1. Stiahne všetky nezaškrtnuté (checked=False) položky zo zoznamu 'Tesco Nákup' v Mealie.
2. Rozlíši receptové položky (s food/quantity/unit) od ručných položiek (Domestos, Cif, servítky...).
3. Rozparsuje 'ALT:' alternatívy -> vždy kupuje primárnu surovinu, ALT: uloží ako záložnú náhradu
   pre prípad vypredania v Tescu.
4. Odfiltruje vždy ignorované základy (soľ, voda, korenie) z config/pantry.json.
5. Skontroluje virtuálnu špajzu (data/inventory.json):
   - ak zásoba pokryje potrebu -> presunie do 'covered_by_stock'
   - ak pokryje časť -> zníži potrebné množstvo na doobjednanie
6. Napáruje položky na data/tesco_map.json a prepočíta gramáže na reálny počet balení.
7. Pridá návrhy spotrebného tovaru, ktorý podľa cyklu pravdepodobne dochádza.
8. Výsledok uloží do data/tesco_cart_plan.json (vstup pre Browser agenta aj budúce Chrome rozšírenie).
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from inventory import (
    build_ha_payload,
    load_inventory,
    normalize_key,
    to_base_unit,
)
from mealie_client import MealieClient, PROJECT_ROOT

PANTRY_CFG_PATH = PROJECT_ROOT / "config" / "pantry.json"
TESCO_MAP_PATH = PROJECT_ROOT / "data" / "tesco_map.json"
CART_PLAN_PATH = PROJECT_ROOT / "data" / "tesco_cart_plan.json"


def split_alt_text(raw_text: str) -> tuple[str, list[str]]:
    """Rozdelí text typu 'Kuracie prsia ALT: Steak z tuniaka 115g | ALT: Morčacie prsia'."""
    text = (raw_text or "").strip()
    if "ALT:" not in text:
        return text, []
    parts = re.split(r"\s*\|?\s*ALT:\s*", text)
    primary = parts[0].strip(" ,|")
    alts = [p.strip(" ,|") for p in parts[1:] if p.strip(" ,|")]
    return primary, alts


def load_json_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def build_cart_plan(client: MealieClient) -> dict[str, Any]:
    pantry_cfg = load_json_file(PANTRY_CFG_PATH)
    tesco_map = load_json_file(TESCO_MAP_PATH).get("items", {})
    inv = load_inventory()

    ignore_keys = {normalize_key(x) for x in pantry_cfg.get("always_ignore_in_shopping", [])}
    staple_keys = {normalize_key(x) for x in pantry_cfg.get("pantry_staples_check_stock", [])}
    pantry_stock = inv.get("pantry_stock", {})

    shopping_list = client.get_shopping_list_by_name()
    detail = client.get_shopping_list_detail(shopping_list["id"])
    raw_items = [item for item in detail.get("listItems", []) if not item.get("checked")]

    to_buy: list[dict[str, Any]] = []
    covered_by_stock: list[dict[str, Any]] = []
    ignored: list[dict[str, Any]] = []

    present_keys: set[str] = set()

    for item in raw_items:
        food = item.get("food") or {}
        unit_obj = item.get("unit") or {}
        note = (item.get("note") or "").strip()
        display = (item.get("display") or "").strip()
        qty_raw = float(item.get("quantity") or 0.0)
        is_food = bool(food.get("name"))
        has_recipe = bool(item.get("recipeReferences"))

        if is_food:
            raw_name = food["name"]
            primary_name, alts_from_name = split_alt_text(raw_name)
            _, alts_from_note = split_alt_text(note) if "ALT:" in note else ("", [])
            alternatives = alts_from_name + alts_from_note
            unit_raw = unit_obj.get("name") or unit_obj.get("abbreviation") or "ks"
            needed_qty, needed_unit = to_base_unit(qty_raw if qty_raw > 0 else 1.0, unit_raw)
            source = "recipe" if has_recipe else "mealie_food"
        else:
            primary_name, alternatives = split_alt_text(note or display)
            needed_qty = qty_raw if qty_raw > 0 else 1.0
            needed_unit = "ks"
            source = "manual"

        key = normalize_key(primary_name)
        present_keys.add(key)

        if key in ignore_keys:
            ignored.append({"mealie_item_id": item["id"], "name": primary_name, "reason": "always_ignore"})
            continue

        # Kontrola virtuálnej špajze
        stock_entry = pantry_stock.get(key)
        stock_available = 0.0
        net_needed = needed_qty
        check_pantry_hint = key in staple_keys

        compatible_unit = (
            stock_entry is not None
            and (
                stock_entry.get("unit") == needed_unit
                or {stock_entry.get("unit"), needed_unit} == {"g", "ml"}
            )
        )
        if compatible_unit:
            stock_available = float(stock_entry.get("quantity", 0.0))
            if stock_available >= needed_qty:
                covered_by_stock.append(
                    {
                        "mealie_item_id": item["id"],
                        "name": primary_name,
                        "needed": round(needed_qty, 1),
                        "stock_available": round(stock_available, 1),
                        "unit": needed_unit,
                    }
                )
                continue
            elif stock_available > 0:
                net_needed = round(needed_qty - stock_available, 1)

        # Mapovanie na Tesco produkt a výpočet balení
        mapped = tesco_map.get(key)
        if mapped:
            pkg_size = float(mapped.get("package_size") or 1.0)
            pkg_unit = mapped.get("package_unit") or needed_unit
            if pkg_unit == needed_unit and pkg_size > 0:
                packages = max(1, math.ceil(net_needed / pkg_size))
            else:
                packages = max(1, math.ceil(net_needed))
            if mapped.get("max_packages"):
                packages = min(packages, int(mapped["max_packages"]))
            tesco_info = {
                "mapped": True,
                "mode": mapped.get("mode") or "fixed_url",
                "sort_by_unit_price": (mapped.get("mode") == "best_value_search") or bool(mapped.get("sort_by_unit_price", False)),
                "prefer_weight": bool(mapped.get("prefer_weight", False)),
                "product_name": mapped.get("product_name"),
                "tesco_url": mapped.get("tesco_url"),
                "alt_tesco_url": mapped.get("alt_tesco_url"),
                "skip_if_out_of_stock": bool(mapped.get("skip_if_out_of_stock", False)),
                "must_include_any": mapped.get("must_include_any") or [],
                "must_exclude": mapped.get("must_exclude") or [],
                "search_query": mapped.get("search_query") or primary_name,
                "package_size": pkg_size,
                "package_unit": pkg_unit,
                "packages_to_buy": packages,
                "needed_qty": round(net_needed, 1),
                "needed_unit": needed_unit,
            }
        else:
            tesco_info = {
                "mapped": False,
                "mode": "best_value_search",
                "sort_by_unit_price": True,
                "prefer_weight": False,
                "product_name": None,
                "tesco_url": None,
                "search_query": primary_name,
                "package_size": None,
                "package_unit": None,
                "packages_to_buy": max(1, math.ceil(net_needed)) if needed_unit == "ks" else None,
                "needed_qty": round(net_needed, 1),
                "needed_unit": needed_unit,
            }

        to_buy.append(
            {
                "mealie_item_id": item["id"],
                "key": key,
                "name": primary_name,
                "source": source,
                "raw_display": display or note,
                "needed_qty": round(needed_qty, 1),
                "stock_used": round(stock_available, 1),
                "net_needed_qty": round(net_needed, 1),
                "unit": needed_unit,
                "check_pantry_hint": check_pantry_hint and stock_entry is None,
                "alternatives": alternatives,
                "tesco": tesco_info,
            }
        )

    # Spotrebný tovar z cyklov, ktorý dochádza a ešte nie je na zozname
    ha_summary = build_ha_payload(inv)
    suggested_household = [
        h for h in ha_summary["household_due"] if normalize_key(h["name"]) not in present_keys
    ]

    plan = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "shopping_list_id": shopping_list["id"],
        "shopping_list_name": shopping_list["name"],
        "counts": {
            "total_unchecked_in_mealie": len(raw_items),
            "to_buy": len(to_buy),
            "covered_by_stock": len(covered_by_stock),
            "ignored": len(ignored),
            "suggested_household": len(suggested_household),
        },
        "to_buy": to_buy,
        "covered_by_stock": covered_by_stock,
        "ignored": ignored,
        "suggested_household": suggested_household,
    }

    CART_PLAN_PATH.parent.mkdir(parents=True, exist_ok=True)
    CART_PLAN_PATH.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return plan


def print_cart_plan(plan: dict[str, Any]) -> None:
    c = plan["counts"]
    print(f"\n=== Príprava Tesco nákupu ({plan['shopping_list_name']}) ===")
    print(
        f"Nezaškrtnutých v Mealie: {c['total_unchecked_in_mealie']} | "
        f"Do košíka: {c['to_buy']} | Pokryté špajzou: {c['covered_by_stock']} | "
        f"Ignorované: {c['ignored']}\n"
    )

    recipe_items = [x for x in plan["to_buy"] if x["source"] != "manual"]
    manual_items = [x for x in plan["to_buy"] if x["source"] == "manual"]

    if recipe_items:
        print("🛒 Z receptov / Mealie potraviny:")
        for x in recipe_items:
            t = x["tesco"]
            pkg = f" -> {t['packages_to_buy']}× {t['product_name']}" if t["mapped"] else " (zatiaľ nemapované v Tesco)"
            alt = f" [ALT ak vypredané: {', '.join(x['alternatives'])}]" if x["alternatives"] else ""
            hint = " ⚠️ skontroluj špajzu" if x["check_pantry_hint"] else ""
            print(f"  - {x['name']}: {x['net_needed_qty']:g} {x['unit']}{pkg}{alt}{hint}")
        print()

    if manual_items:
        print("🧴 Ručne pridané položky (zostávajú, kým sa naozaj nekúpia):")
        for x in manual_items:
            t = x["tesco"]
            pkg = f" -> {t['packages_to_buy']}× {t['product_name']}" if t["mapped"] else " (vyhľadať v Tesco)"
            print(f"  - {x['name']} ({x['net_needed_qty']:g} {x['unit']}){pkg}")
        print()

    if plan["covered_by_stock"]:
        print("✅ Pokryté virtuálnou špajzou (netreba kupovať):")
        for x in plan["covered_by_stock"]:
            print(f"  - {x['name']}: treba {x['needed']:g} {x['unit']}, doma ~{x['stock_available']:g} {x['unit']}")
        print()

    if plan["suggested_household"]:
        print("💡 Návrhy spotrebného tovaru (pravdepodobne dochádza):")
        for x in plan["suggested_household"]:
            print(f"  - {x['name']} (kúpené pred {x['days_since']} dňami, cyklus ~{x['avg_interval_days']} dní)")
        print()

    print(f"Plán košíka uložený do: {CART_PLAN_PATH}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Príprava Tesco nákupu z Mealie")
    parser.add_argument("--prepare", action="store_true", help="Pripraví data/tesco_cart_plan.json")
    args = parser.parse_args()

    client = MealieClient()
    plan = build_cart_plan(client)
    print_cart_plan(plan)
    return 0


if __name__ == "__main__":
    sys.exit(main())
