"""
Plánovač jedálnička pre Mealie (8-dňový cyklus po 2-dňových blokoch).

Pravidlá načítava z config/mealplan_rules.json:
- Sloty: Raňajky, Obed, Večera
- 2-dňové bloky (napr. Pon+Uto, Str+Štv, Pia+Sob, Ned+Pon)
- Porcie: bežne 3 porcie/deň (manželka 1 + Miško 2)
- Utorok (office): Raňajky a Obed iba 1 porcia, Večera 3 porcie
- Neopakuje recepty z posledných N dní (avoid_repeat_days)
- Pri zápise do nákupného zoznamu NIKDY nemaže ručné položky
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from inventory import estimate_shelf_life_days, normalize_key
from mealie_client import MealieClient, PROJECT_ROOT

RULES_PATH = PROJECT_ROOT / "config" / "mealplan_rules.json"
DEFAULT_DRAFT_PATH = PROJECT_ROOT / "data" / "draft_plan.json"

SK_WEEKDAYS = ["Po", "Ut", "St", "Št", "Pi", "So", "Ne"]


def load_rules() -> dict[str, Any]:
    return json.loads(RULES_PATH.read_text(encoding="utf-8"))


def portions_for_slot(plan_day: date, entry_type: str, rules: dict[str, Any]) -> int:
    portions_cfg = rules["portions"]
    default_per_day = int(portions_cfg["default_per_day"])
    wife_only = int(portions_cfg["wife"])

    for office in portions_cfg.get("office_days", []):
        if plan_day.weekday() == int(office["weekday"]):
            if entry_type in office.get("husband_skips", []):
                return wife_only
    return default_per_day


def recipe_weight(recipe: dict[str, Any], rules: dict[str, Any]) -> float:
    weights = rules.get("rating_weights", {})
    rating = recipe.get("rating")
    if rating is None:
        return float(weights.get("unrated", 1.0))
    key = str(int(round(float(rating))))
    return float(weights.get(key, weights.get("unrated", 1.0)))


def _recipe_tag_names(recipe: dict[str, Any]) -> set[str]:
    return {(t.get("name") or "").strip().lower() for t in (recipe.get("tags") or [])}


def is_excluded_recipe(recipe: dict[str, Any], rules: dict[str, Any]) -> bool:
    name = (recipe.get("name") or "").strip().lower()
    for prefix in rules.get("exclude_name_prefixes", []):
        if name.startswith(prefix.strip().lower()):
            return True
    filler_names = {n.strip().lower() for n in rules.get("filler_names", [])}
    if name in filler_names:
        return True
    exclude_tags = {t.strip().lower() for t in rules.get("exclude_tags", [])}
    if _recipe_tag_names(recipe) & exclude_tags:
        return True
    return False


def is_weekend_only_recipe(recipe: dict[str, Any], rules: dict[str, Any]) -> bool:
    name = (recipe.get("name") or "").strip().lower()
    weekend_names = {n.strip().lower() for n in rules.get("weekend_only_names", [])}
    if name in weekend_names:
        return True
    weekend_tags = {t.strip().lower() for t in rules.get("weekend_only_tags", [])}
    return bool(_recipe_tag_names(recipe) & weekend_tags)


def weighted_sample_without_replacement(
    items: list[dict[str, Any]],
    rules: dict[str, Any],
    rng: random.Random,
) -> list[dict[str, Any]]:
    remaining = list(items)
    ordered: list[dict[str, Any]] = []
    while remaining:
        weights = [max(0.01, recipe_weight(r, rules)) for r in remaining]
        picked = rng.choices(remaining, weights=weights, k=1)[0]
        ordered.append(picked)
        remaining.remove(picked)
    return ordered


def pick_recipes_for_slot(
    candidates: list[dict[str, Any]],
    recent_recipe_ids: set[str],
    date_blocks: list[list[date]],
    rules: dict[str, Any],
    rng: random.Random,
) -> list[dict[str, Any] | None]:
    allowed = [r for r in candidates if not is_excluded_recipe(r, rules)]
    if not allowed:
        return [None] * len(date_blocks)

    used_ids: set[str] = set()
    chosen: list[dict[str, Any] | None] = []

    for block_dates in date_blocks:
        is_weekend_block = any(d.weekday() in (5, 6) for d in block_dates)
        eligible = [
            r
            for r in allowed
            if (is_weekend_block or not is_weekend_only_recipe(r, rules))
        ]
        fresh = [r for r in eligible if r["id"] not in recent_recipe_ids and r["id"] not in used_ids]
        unused_recent = [r for r in eligible if r["id"] in recent_recipe_ids and r["id"] not in used_ids]
        fallback = [r for r in eligible if r["id"] in used_ids]

        pool = (
            weighted_sample_without_replacement(fresh, rules, rng)
            + weighted_sample_without_replacement(unused_recent, rules, rng)
            + weighted_sample_without_replacement(fallback, rules, rng)
        )
        pick = pool[0] if pool else None
        if pick:
            used_ids.add(pick["id"])
        chosen.append(pick)
    return chosen


def _recipe_freshness_priority(recipe: dict[str, Any] | None, full_recipe: dict[str, Any] | None) -> int:
    """
    Priorita poradia v 8-dňovom pláne podľa čerstvosti surovín:
    1 = čerstvé pečivo (kaiserka, kornbageta, bageta) -> vždy na prvé dni (1–2)
    2 = čerstvé mäso / šalát -> skoršie dni (1–4)
    3 = ostatné (toustový chlieb, mrazené, konzervy, trvanlivé) -> neskoršie dni
    """
    if not recipe or not full_recipe:
        return 3
    best = 3
    for ing in full_recipe.get("recipeIngredient") or []:
        food = ing.get("food") or {}
        name = (food.get("name") or "").split("ALT:")[0].strip()
        if not name:
            continue
        k = normalize_key(name)
        days = estimate_shelf_life_days(k)
        if days is None:
            continue
        if days <= 2:
            return 1
        if days <= 4:
            best = min(best, 2)
    return best


def _sort_slot_by_freshness(
    client: MealieClient,
    chosen: list[dict[str, Any] | None],
    date_blocks: list[list[date]],
    rules: dict[str, Any],
) -> list[dict[str, Any] | None]:
    """
    Zoradí vybrané bloky v rámci slotu tak, aby recepty s čerstvým pečivom/mäsom
    boli na začiatku 8-dňového cyklu. Víkendové recepty (Palacinky) ostávajú na víkende.
    """
    fixed_indices: set[int] = set()
    movable_indices: list[int] = []
    for idx, rec in enumerate(chosen):
        if rec and is_weekend_only_recipe(rec, rules):
            fixed_indices.add(idx)
        else:
            movable_indices.append(idx)

    if len(movable_indices) <= 1:
        return chosen

    scored: list[tuple[int, int, dict[str, Any] | None]] = []
    for idx in movable_indices:
        rec = chosen[idx]
        full_rec = None
        if rec and rec.get("slug"):
            try:
                full_rec = client.get_recipe(rec["slug"])
            except Exception:
                full_rec = None
        prio = _recipe_freshness_priority(rec, full_rec)
        scored.append((prio, idx, rec))

    scored.sort(key=lambda x: (x[0], x[1]))
    result = list(chosen)
    for target_idx, (_, _, rec) in zip(movable_indices, scored):
        result[target_idx] = rec
    return result


def propose_plan(
    client: MealieClient,
    start_date: date,
    days: int | None = None,
    seed: int | None = None,
    draft_path: Path = DEFAULT_DRAFT_PATH,
) -> dict[str, Any]:
    rules = load_rules()
    plan_days = days or int(rules.get("plan_days", 8))
    block_days = int(rules.get("block_days", 2))
    avoid_days = int(rules.get("avoid_repeat_days", 14))

    rng = random.Random(seed)
    all_recipes = client.get_recipes()
    history_start = start_date - timedelta(days=avoid_days)
    history_end = start_date - timedelta(days=1)
    recent_plans = client.get_mealplans(history_start, history_end)
    recent_recipe_ids = {
        p["recipeId"] for p in recent_plans if p.get("recipeId")
    }

    # Zoskup recepty podľa názvu kategórie
    by_category: dict[str, list[dict[str, Any]]] = {}
    for recipe in all_recipes:
        for cat in recipe.get("recipeCategory") or []:
            cat_name = (cat.get("name") or "").strip().lower()
            by_category.setdefault(cat_name, []).append(recipe)

    # Rozdeľ dni na 2-dňové bloky
    all_dates = [start_date + timedelta(days=i) for i in range(plan_days)]
    date_blocks = [
        all_dates[i : i + block_days] for i in range(0, len(all_dates), block_days)
    ]

    blocks_output: list[dict[str, Any]] = []

    for slot in rules["slots"]:
        entry_type = slot["entry_type"]
        cat_key = slot["category_name"].strip().lower()
        candidates = by_category.get(cat_key, [])
        chosen_recipes = pick_recipes_for_slot(
            candidates, recent_recipe_ids, date_blocks, rules, rng
        )
        chosen_recipes = _sort_slot_by_freshness(client, chosen_recipes, date_blocks, rules)

        for block_idx, block_dates in enumerate(date_blocks):
            recipe = chosen_recipes[block_idx] if block_idx < len(chosen_recipes) else None
            per_day = [
                {
                    "date": d.isoformat(),
                    "weekday": SK_WEEKDAYS[d.weekday()],
                    "portions": portions_for_slot(d, entry_type, rules),
                }
                for d in block_dates
            ]
            total_portions = sum(item["portions"] for item in per_day)

            recipe_servings = 1.0
            if recipe:
                raw_serv = recipe.get("recipeServings")
                if raw_serv and float(raw_serv) > 0:
                    recipe_servings = float(raw_serv)

            scale_factor = round(total_portions / recipe_servings, 2)

            blocks_output.append(
                {
                    "entry_type": entry_type,
                    "slot_label": slot["label_sk"],
                    "block_index": block_idx + 1,
                    "days": per_day,
                    "total_portions": total_portions,
                    "recipe_id": recipe["id"] if recipe else None,
                    "recipe_slug": recipe["slug"] if recipe else None,
                    "recipe_name": recipe["name"] if recipe else "(žiadny recept v kategórii)",
                    "recipe_servings": recipe_servings,
                    "shopping_scale_factor": scale_factor,
                }
            )

    draft = {
        "start_date": start_date.isoformat(),
        "end_date": all_dates[-1].isoformat(),
        "plan_days": plan_days,
        "block_days": block_days,
        "recent_recipes_avoided": len(recent_recipe_ids),
        "blocks": blocks_output,
    }

    draft_path.parent.mkdir(parents=True, exist_ok=True)
    draft_path.write_text(json.dumps(draft, ensure_ascii=False, indent=2), encoding="utf-8")
    return draft


def print_draft(draft: dict[str, Any]) -> None:
    print(f"\nNávrh jedálnička: {draft['start_date']} až {draft['end_date']} ({draft['plan_days']} dní)")
    print(f"(Vyhnutých receptov z histórie: {draft['recent_recipes_avoided']})\n")

    for slot_label in ["Raňajky", "Obed", "Večera"]:
        slot_blocks = [b for b in draft["blocks"] if b["slot_label"] == slot_label]
        if not slot_blocks:
            continue
        print(f"=== {slot_label} ===")
        for b in slot_blocks:
            days_str = " + ".join(f"{d['weekday']} {d['date'][5:]} ({d['portions']}p)" for d in b["days"])
            print(
                f"  [{days_str}] -> {b['recipe_name']} "
                f"[spolu {b['total_portions']} porcií | recept={b['recipe_servings']:g}p -> násobok ×{b['shopping_scale_factor']:g}]"
            )
        print()


def apply_plan(
    client: MealieClient,
    draft_path: Path = DEFAULT_DRAFT_PATH,
    push_shopping: bool = False,
    overwrite: bool = False,
) -> None:
    if not draft_path.exists():
        raise FileNotFoundError(f"Návrh plánu neexistuje: {draft_path}")

    draft = json.loads(draft_path.read_text(encoding="utf-8"))
    existing = client.get_mealplans(draft["start_date"], draft["end_date"])
    existing_map = {
        (item["date"], item["entryType"]): item for item in existing
    }

    created_count = 0
    skipped_count = 0

    for block in draft["blocks"]:
        recipe_id = block.get("recipe_id")
        if not recipe_id:
            continue
        recipe_servings = float(block.get("recipe_servings") or 1.0) or 1.0
        for day_info in block["days"]:
            key = (day_info["date"], block["entry_type"])
            if key in existing_map:
                if overwrite:
                    client.delete_mealplan(existing_map[key]["id"])
                else:
                    skipped_count += 1
                    continue
            day_scale = round(float(day_info["portions"]) / recipe_servings, 2)
            client.create_mealplan(
                plan_date=day_info["date"],
                entry_type=block["entry_type"],
                recipe_id=recipe_id,
                recipe_scale=day_scale,
            )
            created_count += 1

    print(f"Zápis do Mealie hotový: pridaných {created_count}, preskočených (už existovali) {skipped_count}.")

    if push_shopping:
        shopping_list = client.get_shopping_list_by_name()
        list_id = shopping_list["id"]
        pushed = 0
        for block in draft["blocks"]:
            recipe_id = block.get("recipe_id")
            scale = float(block.get("shopping_scale_factor", 1.0))
            if not recipe_id or scale <= 0:
                continue
            client.add_recipe_to_shopping_list(
                list_id=list_id,
                recipe_id=recipe_id,
                increment_quantity=scale,
            )
            pushed += 1
        print(
            f"Suroviny z {pushed} blokov boli pridané do zoznamu '{shopping_list['name']}' "
            "(ručné položky zostali nedotknuté)."
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Plánovač jedálnička pre Mealie")
    parser.add_argument("--propose", action="store_true", help="Vygeneruje návrh 8-dňového plánu do data/draft_plan.json")
    parser.add_argument("--apply", action="store_true", help="Zapíše schválený návrh z data/draft_plan.json do Mealie")
    parser.add_argument("--push-shopping", action="store_true", help="Spolu s --apply pridá suroviny do Mealie Tesco Nákup")
    parser.add_argument("--overwrite", action="store_true", help="Prepíše existujúce záznamy v rovnaké dni/sloty")
    parser.add_argument("--start", type=str, default=None, help="Začiatočný dátum YYYY-MM-DD (predvolene zajtra)")
    parser.add_argument("--days", type=int, default=None, help="Počet dní (predvolene 8)")
    parser.add_argument("--seed", type=int, default=None, help="Voliteľný seed pre reprodukovateľný návrh")
    args = parser.parse_args()

    client = MealieClient()

    if args.propose:
        start_dt = date.fromisoformat(args.start) if args.start else (date.today() + timedelta(days=1))
        draft = propose_plan(client, start_date=start_dt, days=args.days, seed=args.seed)
        print_draft(draft)
        print(f"Návrh uložený do: {DEFAULT_DRAFT_PATH}")
        return 0

    if args.apply:
        apply_plan(client, push_shopping=args.push_shopping, overwrite=args.overwrite)
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
