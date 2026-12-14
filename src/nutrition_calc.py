"""
Výpočet kalórií a makier (kcal, bielkoviny, sacharidy, tuky, vláknina) na 1 porciu
pre všetky recepty v Mealie na základe lokálnej tabuľky data/nutrition_db.json
(hodnoty podľa Kalorických tabuliek / slovenských potravín).

Použitie:
  python src/nutrition_calc.py --extract      # Stiahne recepty a vypíše unikátne suroviny
  python src/nutrition_calc.py --calculate    # Spočíta kalórie a makrá pre všetky recepty
  python src/nutrition_calc.py --apply        # Zapíše nutrition + showNutrition=true do Mealie
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from inventory import normalize_key, normalize_unit, to_base_unit
from mealie_client import MealieClient, PROJECT_ROOT

CACHE_PATH = PROJECT_ROOT / "data" / "cache" / "all_recipes_full.json"
NUTRITION_DB_PATH = PROJECT_ROOT / "data" / "nutrition_db.json"
REPORT_PATH = PROJECT_ROOT / "data" / "nutrition_report.json"


def extract_recipes(client: MealieClient) -> list[dict[str, Any]]:
    summaries = client.get_recipes()
    full: list[dict[str, Any]] = []
    foods: dict[str, dict[str, Any]] = {}

    for s in summaries:
        r = client.get_recipe(s["slug"])
        full.append(r)
        for ing in r.get("recipeIngredient") or []:
            food_obj = ing.get("food") or {}
            raw_name = food_obj.get("name") or ing.get("note") or ing.get("display") or ""
            unit_obj = ing.get("unit") or {}
            unit_name = normalize_unit(unit_obj.get("name") or unit_obj.get("abbreviation"))
            key = normalize_key(raw_name)
            if not key:
                continue
            if key not in foods:
                foods[key] = {"name": raw_name, "units": set(), "count": 0}
            foods[key]["units"].add(unit_name)
            foods[key]["count"] += 1

    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(json.dumps(full, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"Stiahnutých {len(full)} receptov. Unikátnych surovín: {len(foods)}")
    for k, v in sorted(foods.items(), key=lambda kv: (-kv[1]["count"], kv[0])):
        units_str = ",".join(sorted(v["units"]))
        print(f"{k} | {v['name']} | units=[{units_str}] | uses={v['count']}")
    return full


def load_cached_recipes(client: MealieClient | None = None) -> list[dict[str, Any]]:
    if CACHE_PATH.exists():
        return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    if client is None:
        client = MealieClient()
    return extract_recipes(client)


def calculate_all(recipes: list[dict[str, Any]]) -> dict[str, Any]:
    if not NUTRITION_DB_PATH.exists():
        raise FileNotFoundError(f"Chýba {NUTRITION_DB_PATH}")
    db = json.loads(NUTRITION_DB_PATH.read_text(encoding="utf-8")).get("foods", {})

    results: list[dict[str, Any]] = []
    missing_foods: dict[str, set[str]] = {}

    for r in recipes:
        servings_raw = r.get("recipeServings")
        servings = float(servings_raw) if servings_raw and float(servings_raw) > 0 else 1.0

        totals = {"kcal": 0.0, "protein": 0.0, "carbs": 0.0, "fat": 0.0, "fiber": 0.0}
        unknown_in_recipe: list[str] = []
        ing_count = 0

        for ing in r.get("recipeIngredient") or []:
            food_obj = ing.get("food") or {}
            raw_name = food_obj.get("name") or ing.get("note") or ing.get("display") or ""
            key = normalize_key(raw_name)
            if not key:
                continue

            qty = float(ing.get("quantity") or 0.0)
            unit_obj = ing.get("unit") or {}
            unit_raw = unit_obj.get("name") or unit_obj.get("abbreviation") or "ks"
            qty_base, unit_base = to_base_unit(qty, unit_raw)

            if qty_base <= 0:
                continue

            ing_count += 1
            entry = db.get(key)
            if not entry:
                unknown_in_recipe.append(f"{raw_name} ({qty_base:g} {unit_base})")
                missing_foods.setdefault(key, set()).add(unit_base)
                continue

            # Prepočet na 100 g / 100 ml
            if unit_base in ("g", "ml"):
                grams = qty_base * float(entry.get("density", 1.0)) if unit_base == "ml" else qty_base
            elif unit_base == "ks":
                grams = qty_base * float(entry.get("grams_per_piece", 50.0))
            elif unit_base in ("lyzica", "pl", "polievkova lyzica", "lyzice"):
                grams = qty_base * float(entry.get("grams_per_tbsp", 15.0))
            elif unit_base in ("lyzicka", "cl", "cajova lyzicka", "lyzicky"):
                grams = qty_base * float(entry.get("grams_per_tsp", 5.0))
            elif unit_base in ("hrncek", "salka", "cup"):
                grams = qty_base * float(entry.get("grams_per_cup", 200.0))
            elif unit_base == "konzerva":
                grams = qty_base * float(entry.get("grams_per_can", 397.0))
            elif unit_base in ("plat", "platy", "platok"):
                grams = qty_base * float(entry.get("grams_per_piece", 25.0))
            else:
                grams = qty_base * float(entry.get("grams_per_piece", 10.0))

            factor = grams / 100.0
            totals["kcal"] += float(entry.get("kcal", 0.0)) * factor
            totals["protein"] += float(entry.get("protein", 0.0)) * factor
            totals["carbs"] += float(entry.get("carbs", 0.0)) * factor
            totals["fat"] += float(entry.get("fat", 0.0)) * factor
            totals["fiber"] += float(entry.get("fiber", 0.0)) * factor

        per_serving = {
            "calories": str(round(totals["kcal"] / servings)),
            "proteinContent": str(round(totals["protein"] / servings, 1)),
            "carbohydrateContent": str(round(totals["carbs"] / servings, 1)),
            "fatContent": str(round(totals["fat"] / servings, 1)),
            "fiberContent": str(round(totals["fiber"] / servings, 1)),
        }

        cats = [c.get("name") for c in (r.get("recipeCategory") or []) if c.get("name")]
        results.append(
            {
                "id": r["id"],
                "slug": r["slug"],
                "name": r["name"],
                "category": cats[0] if cats else "(bez kategórie)",
                "servings": servings,
                "ingredients_counted": ing_count,
                "unknown_ingredients": unknown_in_recipe,
                "nutrition": per_serving,
            }
        )

    report = {
        "total_recipes": len(results),
        "missing_foods_count": len(missing_foods),
        "missing_foods": {k: sorted(v) for k, v in sorted(missing_foods.items())},
        "recipes": results,
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def apply_nutrition(client: MealieClient, report: dict[str, Any]) -> None:
    updated = 0
    skipped = 0
    for item in report["recipes"]:
        if item["ingredients_counted"] == 0:
            skipped += 1
            continue
        payload = {
            "nutrition": item["nutrition"],
            "settings": {"showNutrition": True},
        }
        client.patch_recipe(item["slug"], payload)
        updated += 1
    print(f"Zapísané kalórie a makrá do Mealie: {updated} receptov (preskočených bez surovín: {skipped}).")


def main() -> int:
    parser = argparse.ArgumentParser(description="Výpočet a zápis kalórií pre Mealie recepty")
    parser.add_argument("--extract", action="store_true", help="Stiahne recepty a vypíše unikátne suroviny")
    parser.add_argument("--calculate", action="store_true", help="Vypočíta kalórie a makrá pre všetky recepty")
    parser.add_argument("--apply", action="store_true", help="Zapíše vypočítané kalórie do Mealie")
    args = parser.parse_args()

    if args.extract:
        client = MealieClient()
        extract_recipes(client)
        return 0

    if args.calculate or args.apply:
        recipes = load_cached_recipes()
        report = calculate_all(recipes)
        print(f"Spočítaných receptov: {report['total_recipes']} | Chýbajúcich surovín v DB: {report['missing_foods_count']}")
        if report["missing_foods"]:
            print("Chýbajúce suroviny:", report["missing_foods"])
        for r in report["recipes"]:
            n = r["nutrition"]
            warn = f" [CHÝBA: {', '.join(r['unknown_ingredients'])}]" if r["unknown_ingredients"] else ""
            print(
                f"  [{r['category']}] {r['name']} ({r['servings']:g}p): "
                f"{n['calories']} kcal | B {n['proteinContent']}g | S {n['carbohydrateContent']}g | T {n['fatContent']}g{warn}"
            )
        if args.apply:
            client = MealieClient()
            apply_nutrition(client, report)
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
