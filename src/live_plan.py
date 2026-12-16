"""
Správa živého aktuálneho jedálnička v Mealie (záložka 'Aktuálny plán'):
- načítanie naplánovaných jedál z Mealie (dnes až +10 dní) vrátane kontroly čerstvosti surovín
- posun jedla o +1 deň (Obaja / Len Miško / Len Alica)
- kontrola dátumu spotreby (mäso, pečivo, zelenina...) PRED potvrdením posunu
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from inventory import (
    estimate_shelf_life_days,
    export_for_ha,
    load_inventory,
    normalize_key,
    save_inventory,
    to_base_unit,
)
from mealie_client import MealieClient
from tesco_email import _trigger_ha_entity_refresh

SLOT_ORDER = {"breakfast": 0, "lunch": 1, "dinner": 2, "side": 3}
SLOT_LABELS = {
    "breakfast": "Raňajky",
    "lunch": "Obed",
    "dinner": "Večera",
    "side": "Snack",
}
SK_WEEKDAYS = ["Po", "Ut", "St", "Št", "Pi", "So", "Ne"]


def _fmt_sk_date(iso_str: str) -> str:
    try:
        d = date.fromisoformat(iso_str)
        return f"{d.day}.{d.month}."
    except ValueError:
        return iso_str


def _pantry_expiry_lookup(inv: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Vráti mapu normalizovaný_kľúč -> {name, expires_at, frozen, quantity, unit}."""
    out: dict[str, dict[str, Any]] = {}
    for key, item in inv.get("pantry_stock", {}).items():
        if float(item.get("quantity", 0)) <= 0:
            continue
        exp = item.get("expires_at")
        if not exp and not item.get("frozen"):
            shelf = estimate_shelf_life_days(key)
            if shelf and item.get("last_updated"):
                try:
                    exp = (date.fromisoformat(item["last_updated"]) + timedelta(days=shelf)).isoformat()
                except ValueError:
                    exp = None
        if exp:
            out[key] = {
                "name": item.get("name", key),
                "expires_at": exp,
                "frozen": bool(item.get("frozen")),
                "quantity": item.get("quantity", 0),
                "unit": item.get("unit", ""),
            }
    return out


def _get_recipe_perishables(
    recipe: dict[str, Any],
    meal_date: date,
    expiry_map: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Nájde krátkotrvanlivé suroviny v recepte a porovná ich s dátumom varenia."""
    today = date.today()
    found: list[dict[str, Any]] = []
    seen: set[str] = set()

    for ing in recipe.get("recipeIngredient") or []:
        food = ing.get("food") or {}
        food_name = (food.get("name") or "").split("ALT:")[0].strip()
        if not food_name:
            continue
        k = normalize_key(food_name)
        if k in seen:
            continue

        # Hľadaj presný kľúč alebo podreťazec v expiry_map
        matched = expiry_map.get(k)
        if not matched:
            for pk, pval in expiry_map.items():
                if pk in k or k in pk:
                    matched = pval
                    break
        if not matched or matched.get("frozen"):
            continue

        exp_dt = date.fromisoformat(matched["expires_at"])
        days_left = (exp_dt - today).days
        days_after_expiry = (meal_date - exp_dt).days
        # Zaujímajú nás len suroviny s krátkou spotrebou (<= 10 dní alebo už po/na hrane)
        if days_left <= 10 or days_after_expiry >= 0:
            seen.add(k)
            found.append(
                {
                    "key": k,
                    "name": matched["name"],
                    "expires_at": matched["expires_at"],
                    "expires_label": _fmt_sk_date(matched["expires_at"]),
                    "days_left": days_left,
                    "days_after_expiry_on_meal": days_after_expiry,
                }
            )
    found.sort(key=lambda x: x["expires_at"])
    return found


def get_live_mealplan(
    client: MealieClient,
    start_date: date | None = None,
    days: int = 11,
) -> dict[str, Any]:
    today = date.today()
    start = start_date or (today - timedelta(days=1))
    end = start + timedelta(days=max(1, days - 1))
    items = client.get_mealplans(start, end)
    inv = load_inventory()
    expiry_map = _pantry_expiry_lookup(inv)

    recipe_cache: dict[str, dict[str, Any]] = {}
    entries: list[dict[str, Any]] = []

    for it in items:
        d_str = it.get("date")
        if not d_str:
            continue
        d_obj = date.fromisoformat(d_str)
        e_type = it.get("entryType") or "dinner"
        recipe_summary = it.get("recipe") or {}
        slug = recipe_summary.get("slug")
        recipe_name = recipe_summary.get("name") or it.get("title") or it.get("text") or "(Poznámka)"

        perishables: list[dict[str, Any]] = []
        if slug:
            if slug not in recipe_cache:
                try:
                    recipe_cache[slug] = client.get_recipe(slug)
                except Exception:
                    recipe_cache[slug] = {}
            if recipe_cache[slug]:
                perishables = _get_recipe_perishables(recipe_cache[slug], d_obj, expiry_map)

        rel_tag = "Včera" if d_obj == today - timedelta(days=1) else ("Dnes" if d_obj == today else "")
        entries.append(
            {
                "id": it.get("id"),
                "date": d_str,
                "date_label": _fmt_sk_date(d_str),
                "weekday": SK_WEEKDAYS[d_obj.weekday()],
                "relative_tag": rel_tag,
                "entry_type": e_type,
                "slot_label": SLOT_LABELS.get(e_type, e_type),
                "recipe_id": it.get("recipeId") or recipe_summary.get("id"),
                "recipe_slug": slug,
                "recipe_name": recipe_name,
                "title": it.get("title") or "",
                "text": it.get("text") or "",
                "recipe_scale": float(it.get("recipeScale") or 1.0),
                "perishables": perishables,
            }
        )

    entries.sort(key=lambda e: (e["date"], SLOT_ORDER.get(e["entry_type"], 9)))
    return {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "entries": entries,
    }


def preview_shift_meal(
    client: MealieClient,
    start_date_str: str,
    entry_type: str,
    shift_days: int = 1,
    mode: str = "both",
) -> dict[str, Any]:
    """
    Vypočíta náhľad posunu jedla + skontroluje trvanlivosť všetkých dotknutých surovín.
    mode:
      - 'both'  -> posunie všetky jedlá daného slotu od start_date_str o +shift_days
      - 'misko' -> Miško nejedol (2 porcie), pridá zvyšok pre Miška na zajtra bez rozbitia týždňa
      - 'alica' -> Alica nejedla (1 porcia), pridá zvyšok pre Alicu na zajtra
    """
    start_dt = date.fromisoformat(start_date_str)
    end_dt = start_dt + timedelta(days=12)
    all_items = client.get_mealplans(start_dt, end_dt)
    slot_items = [
        it for it in all_items
        if it.get("entryType") == entry_type and (it.get("date") or "") >= start_date_str
    ]
    slot_items.sort(key=lambda it: it.get("date") or "")

    inv = load_inventory()
    expiry_map = _pantry_expiry_lookup(inv)
    recipe_cache: dict[str, dict[str, Any]] = {}

    warnings: list[dict[str, Any]] = []
    changes: list[dict[str, Any]] = []

    if shift_days > 2:
        warnings.append(
            {
                "severity": "warn",
                "message": f"Posúvaš jedlá o {shift_days} dni — pri dlhšom posune skontroluj čerstvosť všetkých potravín v chladničke.",
            }
        )

    if mode in ("misko", "alica"):
        target = next((it for it in slot_items if it.get("date") == start_date_str), None)
        if not target:
            raise ValueError(f"Pre {start_date_str} ({SLOT_LABELS.get(entry_type, entry_type)}) sa nenašlo žiadne jedlo.")
        recipe_summary = target.get("recipe") or {}
        r_name = recipe_summary.get("name") or target.get("title") or "Jedlo"
        who = "Miško (2 porcie)" if mode == "misko" else "Alicka (1 porcia)"
        next_day = (start_dt + timedelta(days=shift_days)).isoformat()
        changes.append(
            {
                "action": "leftover",
                "recipe_name": r_name,
                "from_date": start_date_str,
                "to_date": next_day,
                "summary": f"Pridá poznámku na {_fmt_sk_date(next_day)}: Zvyšok – {who}: {r_name}",
            }
        )
        slug = recipe_summary.get("slug")
        if slug:
            rec = client.get_recipe(slug)
            for per in _get_recipe_perishables(rec, date.fromisoformat(next_day), expiry_map):
                if per["days_after_expiry_on_meal"] > 0:
                    warnings.append(
                        {
                            "severity": "danger",
                            "message": f"⚠️ {per['name']} (spotreba do {per['expires_label']}) by bolo na {_fmt_sk_date(next_day)} po termíne — radšej zamraz alebo zjedz skôr!",
                        }
                    )
        return {
            "mode": mode,
            "entry_type": entry_type,
            "slot_label": SLOT_LABELS.get(entry_type, entry_type),
            "start_date": start_date_str,
            "shift_days": shift_days,
            "changes": changes,
            "warnings": warnings,
        }

    # mode == 'smart_end': dnešné jedlo presuň až na koniec cyklu (ostatné jedlá s mäsom ostanú na svojich bezpečných dňoch!)
    if mode == "smart_end":
        if not slot_items:
            raise ValueError(f"Od {start_date_str} sa pre {SLOT_LABELS.get(entry_type, entry_type)} nenašli žiadne naplánované jedlá.")
        first_it = slot_items[0]
        last_dt = date.fromisoformat(slot_items[-1]["date"])
        target_dt = last_dt + timedelta(days=1)
        recipe_summary = first_it.get("recipe") or {}
        r_name = recipe_summary.get("name") or first_it.get("title") or "(Poznámka)"
        slug = recipe_summary.get("slug")
        changes.append(
            {
                "action": "shift",
                "id": first_it.get("id"),
                "recipe_id": first_it.get("recipeId") or recipe_summary.get("id"),
                "recipe_name": r_name,
                "recipe_scale": float(first_it.get("recipeScale") or 1.0),
                "title": first_it.get("title") or "",
                "text": first_it.get("text") or "",
                "from_date": first_it["date"],
                "to_date": target_dt.isoformat(),
                "summary": f"🧠 {r_name}: {_fmt_sk_date(first_it['date'])} → {_fmt_sk_date(target_dt.isoformat())} (ostatné jedlá s čerstvými surovinami sa neposúvajú!)",
            }
        )
        if slug:
            try:
                rec = client.get_recipe(slug)
            except Exception:
                rec = {}
            if rec:
                for per in _get_recipe_perishables(rec, target_dt, expiry_map):
                    if per["days_after_expiry_on_meal"] > 0:
                        warnings.append(
                            {
                                "severity": "danger",
                                "message": f"⚠️ Aj dnešné jedlo obsahuje {per['name']} (spotreba do {per['expires_label']}) — na {_fmt_sk_date(target_dt.isoformat())} by bolo po termíne, zamraz ho!",
                            }
                        )
        return {
            "mode": "smart_end",
            "entry_type": entry_type,
            "slot_label": SLOT_LABELS.get(entry_type, entry_type),
            "start_date": start_date_str,
            "shift_days": (target_dt - date.fromisoformat(first_it["date"])).days,
            "changes": changes,
            "warnings": warnings,
            "suggest_smart_end": False,
        }

    # mode == 'both': posuň celý reťazec slotu o +shift_days
    if not slot_items:
        raise ValueError(f"Od {start_date_str} sa pre {SLOT_LABELS.get(entry_type, entry_type)} nenašli žiadne naplánované jedlá.")

    for it in slot_items:
        old_dt = date.fromisoformat(it["date"])
        new_dt = old_dt + timedelta(days=shift_days)
        recipe_summary = it.get("recipe") or {}
        r_name = recipe_summary.get("name") or it.get("title") or "(Poznámka)"
        slug = recipe_summary.get("slug")

        changes.append(
            {
                "action": "shift",
                "id": it.get("id"),
                "recipe_id": it.get("recipeId") or recipe_summary.get("id"),
                "recipe_name": r_name,
                "recipe_scale": float(it.get("recipeScale") or 1.0),
                "title": it.get("title") or "",
                "text": it.get("text") or "",
                "from_date": old_dt.isoformat(),
                "to_date": new_dt.isoformat(),
                "summary": f"{r_name}: {_fmt_sk_date(old_dt.isoformat())} → {_fmt_sk_date(new_dt.isoformat())}",
            }
        )

        if slug:
            if slug not in recipe_cache:
                try:
                    recipe_cache[slug] = client.get_recipe(slug)
                except Exception:
                    recipe_cache[slug] = {}
            if recipe_cache[slug]:
                for per in _get_recipe_perishables(recipe_cache[slug], new_dt, expiry_map):
                    if per["days_after_expiry_on_meal"] > 0:
                        warnings.append(
                            {
                                "severity": "danger",
                                "message": f"⚠️ {per['name']} (spotreba do {per['expires_label']}) v recepte „{r_name}“ sa posúva na {_fmt_sk_date(new_dt.isoformat())} (+{per['days_after_expiry_on_meal']} d po termíne) — zamraz alebo neposúvaj!",
                            }
                        )
                    elif per["days_after_expiry_on_meal"] == 0:
                        warnings.append(
                            {
                                "severity": "warn",
                                "message": f"⏳ {per['name']} (spotreba do {per['expires_label']}) v recepte „{r_name}“ bude na {_fmt_sk_date(new_dt.isoformat())} na hrane čerstvosti.",
                            }
                        )

    # Ak reťazový posun spôsobí problém s čerstvosťou na neskoršom dni, skús či presun len dnešného jedla na koniec spôsobí MENEJ konfliktov
    domino_danger_count = sum(1 for w in warnings if w.get("severity") == "danger")
    suggest_smart_end = False
    smart_end_note = None
    if domino_danger_count > 0 and len(slot_items) >= 2:
        first_it = slot_items[0]
        last_dt = date.fromisoformat(slot_items[-1]["date"])
        target_dt = last_dt + timedelta(days=1)
        f_slug = (first_it.get("recipe") or {}).get("slug")
        smart_danger_count = 0
        if f_slug and f_slug in recipe_cache and recipe_cache[f_slug]:
            smart_danger_count = sum(
                1
                for p in _get_recipe_perishables(recipe_cache[f_slug], target_dt, expiry_map)
                if p["days_after_expiry_on_meal"] > 0
            )
        if smart_danger_count < domino_danger_count:
            suggest_smart_end = True
            f_name = (first_it.get("recipe") or {}).get("name") or first_it.get("title") or "Toto jedlo"
            smart_end_note = (
                f"💡 Lepšia možnosť: presunúť len „{f_name}“ na koniec cyklu ({_fmt_sk_date(target_dt.isoformat())}) "
                f"— ostatné jedlá s čerstvým mäsom/zeleninou ostanú na svojich bezpečných dňoch!"
            )

    return {
        "mode": "both",
        "entry_type": entry_type,
        "slot_label": SLOT_LABELS.get(entry_type, entry_type),
        "start_date": start_date_str,
        "shift_days": shift_days,
        "changes": changes,
        "warnings": warnings,
        "suggest_smart_end": suggest_smart_end,
        "smart_end_note": smart_end_note,
    }


def apply_shift_meal(
    client: MealieClient,
    start_date_str: str,
    entry_type: str,
    shift_days: int = 1,
    mode: str = "both",
    skip_note: str = "Mimo plánu",
) -> dict[str, Any]:
    preview = preview_shift_meal(client, start_date_str, entry_type, shift_days=shift_days, mode=mode)

    if mode in ("misko", "alica"):
        ch = preview["changes"][0]
        who = "Miško (2p)" if mode == "misko" else "Alicka (1p)"
        client.create_mealplan(
            plan_date=ch["to_date"],
            entry_type=entry_type,
            recipe_id=None,
            title=f"Zvyšok – {who}: {ch['recipe_name']}",
            text=f"Presunuté z {_fmt_sk_date(start_date_str)} ({skip_note})",
            recipe_scale=1.0,
        )
        _trigger_ha_entity_refresh()
        return {"ok": True, "mode": mode, "moved_count": 1, "warnings": preview["warnings"]}

    # mode == 'both' alebo 'smart_end': zmaž pôvodné a zapíš na nové dátumy (od posledného, aby nevznikali duplicity)
    for ch in reversed(preview["changes"]):
        if ch.get("id") is not None:
            client.delete_mealplan(ch["id"])
        client.create_mealplan(
            plan_date=ch["to_date"],
            entry_type=entry_type,
            recipe_id=ch.get("recipe_id"),
            title=ch.get("title") or "",
            text=ch.get("text") or "",
            recipe_scale=float(ch.get("recipe_scale") or 1.0),
        )

    if skip_note:
        client.create_mealplan(
            plan_date=start_date_str,
            entry_type=entry_type,
            recipe_id=None,
            title=skip_note,
            text=f"Posunuté o +{shift_days} d",
            recipe_scale=1.0,
        )

    _trigger_ha_entity_refresh()
    return {
        "ok": True,
        "mode": "both",
        "moved_count": len(preview["changes"]),
        "warnings": preview["warnings"],
    }


def _group_consecutive_blocks(slot_items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Zoskupí po sebe idúce dni s rovnakým receptom do 2-dňových (alebo 1-dňových) blokov."""
    blocks: list[list[dict[str, Any]]] = []
    for it in slot_items:
        rid = it.get("recipeId") or (it.get("recipe") or {}).get("id")
        if blocks and rid and (blocks[-1][0].get("recipeId") or (blocks[-1][0].get("recipe") or {}).get("id")) == rid:
            blocks[-1].append(it)
        else:
            blocks.append([it])
    return blocks


def _block_earliest_expiry(
    block: list[dict[str, Any]],
    client: MealieClient,
    recipe_cache: dict[str, dict[str, Any]],
    expiry_map: dict[str, dict[str, Any]],
) -> tuple[str, str | None]:
    """Vráti (min_expires_at_iso, najnaliehavejšia_surovina) pre blok receptu."""
    rec_summary = block[0].get("recipe") or {}
    slug = rec_summary.get("slug")
    if not slug:
        return ("9999-12-31", None)
    if slug not in recipe_cache:
        try:
            recipe_cache[slug] = client.get_recipe(slug)
        except Exception:
            recipe_cache[slug] = {}
    rec = recipe_cache.get(slug) or {}
    if not rec:
        return ("9999-12-31", None)
    perishables = _get_recipe_perishables(rec, date.today(), expiry_map)
    if not perishables:
        return ("9999-12-31", None)
    earliest = perishables[0]
    return (earliest["expires_at"], f"{earliest['name']} (do {earliest['expires_label']})")


def preview_smart_reorder(client: MealieClient, days: int = 10) -> dict[str, Any]:
    """
    Zoradí nadchádzajúce jedlá (od dnes) v rámci každého slotu (Raňajky/Obed/Večera)
    podľa najskoršieho dátumu spotreby surovín (pečivo a čerstvé mäso na prvé dni,
    trvanlivé/mrazené na koniec). Zachováva bloky aj víkendové recepty (Palacinky).
    """
    today = date.today()
    end = today + timedelta(days=max(1, days - 1))
    all_items = client.get_mealplans(today, end)
    inv = load_inventory()
    expiry_map = _pantry_expiry_lookup(inv)
    recipe_cache: dict[str, dict[str, Any]] = {}

    changes: list[dict[str, Any]] = []
    conflicts_before = 0
    conflicts_after = 0

    for entry_type in ("breakfast", "lunch", "dinner"):
        slot_items = [
            it for it in all_items
            if it.get("entryType") == entry_type and (it.get("recipeId") or (it.get("recipe") or {}).get("id"))
        ]
        slot_items.sort(key=lambda it: it.get("date") or "")
        if len(slot_items) < 2:
            continue

        target_dates = [it["date"] for it in slot_items]
        blocks = _group_consecutive_blocks(slot_items)

        # Spočítaj konflikty pred usporiadaním
        for it in slot_items:
            slug = (it.get("recipe") or {}).get("slug")
            if slug:
                if slug not in recipe_cache:
                    try:
                        recipe_cache[slug] = client.get_recipe(slug)
                    except Exception:
                        recipe_cache[slug] = {}
                if recipe_cache[slug]:
                    conflicts_before += sum(
                        1 for p in _get_recipe_perishables(recipe_cache[slug], date.fromisoformat(it["date"]), expiry_map)
                        if p["days_after_expiry_on_meal"] > 0
                    )

        # Víkendové recepty (Palacinky) ostávajú zafixované na pôvodnom mieste
        fixed_mask = [
            "palacink" in ((b[0].get("recipe") or {}).get("name") or "").lower()
            for b in blocks
        ]
        movable_indices = [i for i, is_fixed in enumerate(fixed_mask) if not is_fixed]
        if len(movable_indices) <= 1:
            conflicts_after += conflicts_before
            continue

        scored: list[tuple[str, int, list[dict[str, Any]], str | None]] = []
        for idx in movable_indices:
            min_exp, urgent_label = _block_earliest_expiry(blocks[idx], client, recipe_cache, expiry_map)
            scored.append((min_exp, idx, blocks[idx], urgent_label))

        scored.sort(key=lambda x: (x[0], x[1]))
        new_blocks = list(blocks)
        for target_idx, (_, _, blk, _) in zip(movable_indices, scored):
            new_blocks[target_idx] = blk

        new_flat = [it for blk in new_blocks for it in blk]
        for new_date_str, it in zip(target_dates, new_flat):
            rec_summary = it.get("recipe") or {}
            slug = rec_summary.get("slug")
            if slug and recipe_cache.get(slug):
                conflicts_after += sum(
                    1 for p in _get_recipe_perishables(recipe_cache[slug], date.fromisoformat(new_date_str), expiry_map)
                    if p["days_after_expiry_on_meal"] > 0
                )
            if it["date"] != new_date_str:
                r_name = rec_summary.get("name") or it.get("title") or "Jedlo"
                _, urgent_label = _block_earliest_expiry([it], client, recipe_cache, expiry_map)
                reason = f" ({urgent_label})" if urgent_label else ""
                changes.append(
                    {
                        "id": it.get("id"),
                        "entry_type": entry_type,
                        "slot_label": SLOT_LABELS.get(entry_type, entry_type),
                        "recipe_id": it.get("recipeId") or rec_summary.get("id"),
                        "recipe_name": r_name,
                        "recipe_scale": float(it.get("recipeScale") or 1.0),
                        "title": it.get("title") or "",
                        "text": it.get("text") or "",
                        "from_date": it["date"],
                        "to_date": new_date_str,
                        "summary": f"[{SLOT_LABELS.get(entry_type, entry_type)}] {r_name}{reason}: {_fmt_sk_date(it['date'])} → {_fmt_sk_date(new_date_str)}",
                    }
                )

    return {
        "changes": changes,
        "conflicts_before": conflicts_before,
        "conflicts_after": conflicts_after,
    }


def apply_smart_reorder(client: MealieClient, days: int = 10) -> dict[str, Any]:
    preview = preview_smart_reorder(client, days=days)
    changes = preview["changes"]
    if not changes:
        return {"ok": True, "moved_count": 0, "conflicts_before": preview["conflicts_before"], "conflicts_after": preview["conflicts_after"]}

    # Najprv zmaž všetky menené záznamy, potom ich zapíš na nové dátumy
    for ch in changes:
        if ch.get("id") is not None:
            client.delete_mealplan(ch["id"])
    for ch in changes:
        client.create_mealplan(
            plan_date=ch["to_date"],
            entry_type=ch["entry_type"],
            recipe_id=ch.get("recipe_id"),
            title=ch.get("title") or "",
            text=ch.get("text") or "",
            recipe_scale=float(ch.get("recipe_scale") or 1.0),
        )

    _trigger_ha_entity_refresh()
    return {
        "ok": True,
        "moved_count": len(changes),
        "conflicts_before": preview["conflicts_before"],
        "conflicts_after": preview["conflicts_after"],
    }


def mark_meal_eaten(
    client: MealieClient,
    recipe_slug: str,
    recipe_scale: float = 1.0,
) -> dict[str, Any]:
    """
    Odráta suroviny zjedeného receptu z virtuálnej špajze (data/inventory.json)
    a okamžite obnoví HA senzory (sensor.spajza_zasoby + sensor.spajza_spotreba_upozornenie).
    """
    recipe = client.get_recipe(recipe_slug)
    inv = load_inventory()
    pantry_stock = inv.get("pantry_stock", {})
    deductions: list[dict[str, Any]] = []

    for ing in recipe.get("recipeIngredient") or []:
        food = ing.get("food") or {}
        raw_name = (food.get("name") or "").split("ALT:")[0].strip()
        if not raw_name:
            continue
        k = normalize_key(raw_name)
        matched_key = k if k in pantry_stock else None
        if not matched_key:
            for pk in pantry_stock:
                if pk in k or k in pk:
                    matched_key = pk
                    break
        if not matched_key:
            continue

        item = pantry_stock[matched_key]
        qty_raw = float(ing.get("quantity") or 0.0) * max(0.1, float(recipe_scale or 1.0))
        if qty_raw <= 0:
            continue
        unit_obj = ing.get("unit") or {}
        unit_name = unit_obj.get("name") or unit_obj.get("abbreviation") or "ks"
        qty_base, unit_base = to_base_unit(qty_raw, unit_name)
        if item.get("unit") != unit_base and {item.get("unit"), unit_base} != {"g", "ml"}:
            continue

        before = int(round(float(item.get("quantity", 0))))
        if before <= 0:
            continue
        after = max(0, int(round(before - qty_base)))
        item["quantity"] = after
        item["last_updated"] = date.today().isoformat()
        if after == 0:
            item.pop("expires_at", None)
            item.pop("frozen", None)
        deductions.append(
            {
                "name": item["name"],
                "before": before,
                "after": after,
                "unit": item["unit"],
            }
        )

    if deductions:
        save_inventory(inv)
        export_for_ha(inv, write_smb=False)
        _trigger_ha_entity_refresh()

    return {"ok": True, "deductions": deductions}


def auto_deduct_past_meals(
    client: MealieClient,
    inv: dict[str, Any],
    hours_threshold: int = 48,
) -> bool:
    """
    Automaticky odráta zo špajze suroviny jedál, od ktorých prešlo >= 48 hodín
    a neboli posunuté (bez potreby ručného odklikávania jedál).
    Beží max 1× za 30 minút, každé meal_id odráta najviac raz.
    """
    now = datetime.now()
    last_chk = inv.get("last_auto_deduct_check")
    if last_chk:
        try:
            if (now - datetime.fromisoformat(last_chk)).total_seconds() < 1800:
                return False
        except ValueError:
            pass

    inv["last_auto_deduct_check"] = now.isoformat(timespec="seconds")
    cutoff_day = date.today() - timedelta(days=max(1, hours_threshold // 24))
    start_day = cutoff_day - timedelta(days=6)

    items = client.get_mealplans(start_day, cutoff_day)
    done_ids: list[str] = [str(x) for x in inv.get("auto_deducted_meals", [])]
    done_set = set(done_ids)
    pantry_stock = inv.get("pantry_stock", {})
    recipe_cache: dict[str, dict[str, Any]] = {}
    changed = False

    for it in items:
        meal_id = str(it.get("id") or "")
        rec_summary = it.get("recipe") or {}
        slug = rec_summary.get("slug")
        if not meal_id or not slug or meal_id in done_set:
            continue

        if slug not in recipe_cache:
            try:
                recipe_cache[slug] = client.get_recipe(slug)
            except Exception:
                recipe_cache[slug] = {}
        recipe = recipe_cache.get(slug) or {}
        if not recipe:
            continue

        scale = max(0.1, float(it.get("recipeScale") or 1.0))
        for ing in recipe.get("recipeIngredient") or []:
            food = ing.get("food") or {}
            raw_name = (food.get("name") or "").split("ALT:")[0].strip()
            if not raw_name:
                continue
            k = normalize_key(raw_name)
            matched_key = k if k in pantry_stock else None
            if not matched_key:
                for pk in list(pantry_stock.keys()):
                    if pk in k or k in pk:
                        matched_key = pk
                        break
            if not matched_key:
                continue

            stock = pantry_stock[matched_key]
            qty_raw = float(ing.get("quantity") or 0.0) * scale
            if qty_raw <= 0:
                continue
            unit_obj = ing.get("unit") or {}
            unit_name = unit_obj.get("name") or unit_obj.get("abbreviation") or "ks"
            qty_base, unit_base = to_base_unit(qty_raw, unit_name)
            if stock.get("unit") != unit_base and {stock.get("unit"), unit_base} != {"g", "ml"}:
                continue

            before = int(round(float(stock.get("quantity", 0))))
            if before <= 0:
                continue
            after = max(0, int(round(before - qty_base)))
            if after == 0 and int(stock.get("low_threshold", 0)) == 0:
                pantry_stock.pop(matched_key, None)
            else:
                stock["quantity"] = after
                stock["last_updated"] = date.today().isoformat()
                if after == 0:
                    stock.pop("expires_at", None)
                    stock.pop("frozen", None)
            changed = True

        done_ids.append(meal_id)
        done_set.add(meal_id)

    inv["auto_deducted_meals"] = done_ids[-200:]
    return changed
