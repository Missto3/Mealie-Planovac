"""
Parser a spracovanie doručovacieho e-mailu z Tesco Online ('Zhrnutie objednávky').

Funkcie:
- parse_tesco_delivery_html(html): rozparsuje HTML e-mail od no-reply@mail.tesco.com
  na doručené produkty (s reálnymi váhami a cenami), nedostupné produkty a náhrady.
- build_reconciliation_preview(parsed, client=None): pripraví návrh na schválenie
  (doplnenie špajze, cykly spotrebného tovaru, odškrtnutie v Mealie 'Tesco Nákup').
  Nikdy nič neaplikuje automaticky bez potvrdenia používateľa.
- apply_reconciliation(payload, client=None): po schválení zapíše zmeny do špajze,
  odškrtne potvrdené položky v Mealie a uloží objednávku do histórie.
- fetch_latest_tesco_email_imap(): na vyžiadanie (bez 30-min poolingu / bez Apps Scriptu)
  stiahne najnovší e-mail 'Zhrnutie objednávky' zo štítku Nakupy/Tesco cez Gmail IMAP.
"""

from __future__ import annotations

import argparse
import email
import imaplib
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from email.header import decode_header
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from inventory import (
    add_pantry_purchase,
    estimate_shelf_life_days,
    export_for_ha,
    load_inventory,
    normalize_key,
    record_household_purchase,
    save_inventory,
    to_base_unit,
)
from mealie_client import MealieClient, PROJECT_ROOT, load_env
from shopping_prep import PANTRY_CFG_PATH, TESCO_MAP_PATH, load_json_file, split_alt_text

PENDING_DELIVERY_PATH = PROJECT_ROOT / "data" / "pending_delivery.json"
DELIVERIES_HISTORY_PATH = PROJECT_ROOT / "data" / "tesco_deliveries.json"

SLOVAK_MONTHS: dict[str, int] = {
    "januar": 1,
    "januara": 1,
    "februar": 2,
    "februara": 2,
    "marec": 3,
    "marca": 3,
    "april": 4,
    "aprila": 4,
    "maj": 5,
    "maja": 5,
    "jun": 6,
    "juna": 6,
    "jul": 7,
    "jula": 7,
    "august": 8,
    "augusta": 8,
    "september": 9,
    "septembra": 9,
    "oktober": 10,
    "oktobra": 10,
    "november": 11,
    "novembra": 11,
    "december": 12,
    "decembra": 12,
}

# Spotrebný tovar domácnosti -> kľúče do household_cycles (default interval v dňoch)
HOUSEHOLD_KEYWORDS: dict[str, tuple[str, int]] = {
    "domestos": ("Domestos", 45),
    "cif": ("Cif", 60),
    "kuchynske utierky": ("Koleso servítok", 21),
    "koleso servitok": ("Koleso servítok", 21),
    "toaletny papier": ("Toaletný papier", 21),
    "jar na riad": ("Jar na riad", 45),
    "tablety do umyvacky": ("Tablety do umývačky", 45),
    "praci gel": ("Prací gél", 45),
    "avivaz": ("Aviváž", 45),
    "vrecka do kosa": ("Vrecká do koša", 30),
}

# Synonymá medzi Mealie / ručnými názvami a Tesco názvami v e-maile
DELIVERY_SYNONYMS: dict[str, list[str]] = {
    "cvikla": ["repa cervena", "cervena repa"],
    "hlavkovy salat": ["ladovy salat"],
    "kysle uhorky": ["giana uhorky", "uhorky 6-9 cm", "uhorka zavarana"],
    "uhorka zavarana": ["giana uhorky", "uhorky 6-9 cm"],
    "mrazeny karfiol": ["tesco karfiol", "karfiol"],
    "kukurica z konzervy": ["tesco kukurica", "kukurica"],
    "hrasok z konzervy": ["tesco hrasok", "hrasok"],
    "zelenina z konzervy (mrkva a hrasok)": ["tesco hrasok", "mrkva a hrasok", "hrasok v sladkoslanom"],
    "olej na maso": ["olej"],
    "milbona high protein puding": ["proteinovy puding"],
    "slepacie vajce": ["vajcia", "vajce", "tesco cerstve vajcia"],
    "kysla kapusta": ["kvasena kapusta", "kapusta kvasena"],
    "stuzeny tuk (cera)": ["palma cera", "cera na polevy", "stuzeny tuk"],
    "toaletny papier": ["toaletny papier"],
}

# Kategórie v Tesco e-maile
KNOWN_CATEGORIES = {
    "chladene",
    "mrazene",
    "dalsie produkty",
    "pekaren",
    "ovocie a zelenina",
    "napoje",
    "domacnost",
    "drogeria",
}


class _TescoTableParser(HTMLParser):
    """Extrahuje textové bloky, nadpisy (h2) a riadky tabuliek (tr/td) bez externých knižníc."""

    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self._in_h2 = False
        self._h2_buf: list[str] = []
        self._in_td = False
        self._td_buf: list[str] = []
        self._current_row: list[str] | None = None
        self.events: list[tuple[str, Any]] = []
        self.all_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("style", "script", "head"):
            self._skip = True
            return
        if self._skip:
            return
        if tag == "h2":
            self._in_h2 = True
            self._h2_buf = []
        elif tag == "tr":
            self._current_row = []
        elif tag in ("td", "th"):
            self._in_td = True
            self._td_buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("style", "script", "head"):
            self._skip = False
            return
        if self._skip:
            return
        if tag == "h2" and self._in_h2:
            self._in_h2 = False
            heading = _clean_ws(" ".join(self._h2_buf))
            if heading:
                self.events.append(("h2", heading))
        elif tag in ("td", "th") and self._in_td:
            self._in_td = False
            cell = _clean_ws(" ".join(self._td_buf))
            if self._current_row is not None:
                self._current_row.append(cell)
        elif tag == "tr" and self._current_row is not None:
            non_empty = [c for c in self._current_row if c]
            if non_empty:
                self.events.append(("row", non_empty))
            self._current_row = None

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        cleaned = _clean_ws(data)
        if not cleaned:
            return
        self.all_text.append(cleaned)
        if self._in_h2:
            self._h2_buf.append(cleaned)
        if self._in_td:
            self._td_buf.append(cleaned)


def _clean_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def _parse_eur(text: str) -> float | None:
    m = re.search(r"(-?\d+(?:[.,]\d+)?)\s*€", text or "")
    if not m:
        return None
    return round(float(m.group(1).replace(",", ".")), 2)


def _parse_slovak_date(text: str) -> str | None:
    m = re.search(r"(\d{1,2})\.\s*([A-Za-zÁ-žá-ž]+)\s+(\d{4})", text or "")
    if not m:
        return None
    day = int(m.group(1))
    month_key = normalize_key(m.group(2))
    year = int(m.group(3))
    month = SLOVAK_MONTHS.get(month_key)
    if not month:
        return None
    return date(year, month, day).isoformat()


def extract_pack_quantity(product_name: str, count: int) -> tuple[float | None, str | None]:
    """
    Z názvu produktu v Tesco e-maile vytiahne reálne množstvo v základnej jednotke (g / ml / ks).
    Príklady:
    - 'Bask Ryža lúpaná guľatozrnná 1 kg' x 1 -> (1000, 'g')
    - 'Zemiaky voľné neskoré 0.782KG' x 1 -> (782, 'g')
    - 'Ovogal Farm Vajcia z podstielkového chovu M a L 10 ks' x 2 -> (20, 'ks')
    - 'Tesco Mozzarella Light 125 g' x 5 -> (625, 'g')
    - 'Grill Master Placky tortilla ... 4 x 62,5 g (250 g)' x 2 -> (500, 'g')
    """
    name = (product_name or "").strip()

    # Najprv skús zátvorku typu '(250 g)'
    paren = re.search(r"\((\d+(?:[.,]\d+)?)\s*(kg|g|ml|l|ks)\)", name, re.IGNORECASE)
    if paren:
        val = float(paren.group(1).replace(",", "."))
        qty_base, unit_base = to_base_unit(val * count, paren.group(2))
        return round(qty_base, 2), unit_base

    # Potom posledný výskyt čísla + jednotky (vážený tovar ako 1.068KG, alebo 1 kg, 250 g, 10 ks)
    matches = list(re.finditer(r"(\d+(?:[.,]\d+)?)\s*(kg|g|ml|l|ks)\b", name, re.IGNORECASE))
    if matches:
        last = matches[-1]
        val = float(last.group(1).replace(",", "."))
        qty_base, unit_base = to_base_unit(val * count, last.group(2))
        return round(qty_base, 2), unit_base

    return None, None


def parse_tesco_delivery_html(html_content: str) -> dict[str, Any]:
    """Rozparsuje HTML z Tesco e-mailu 'Zhrnutie objednávky'."""
    parser = _TescoTableParser()
    parser.feed(html_content)

    full_text = "\n".join(parser.all_text)

    order_m = re.search(r"Číslo objednávky\s*([0-9-]+)", full_text)
    order_number = order_m.group(1) if order_m else None

    sub_m = re.search(r"Náhrady:\s*(\d+)", full_text)
    unavail_m = re.search(r"nedostupné produkty\s*(\d+)", full_text, re.IGNORECASE)
    total_m = re.search(r"Celkom:\s*(-?\d+(?:[.,]\d+)?)\s*€", full_text)
    savings_m = re.search(r"Akcie\s*\n\s*(-?\d+(?:[.,]\d+)?)\s*€", full_text)
    slot_m = re.search(r"(\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2})", full_text)

    delivery_date = _parse_slovak_date(full_text) or date.today().isoformat()

    section = "header"
    current_category = ""
    unavailable: list[dict[str, Any]] = []
    substitutions: list[dict[str, Any]] = []
    delivered: list[dict[str, Any]] = []

    for kind, payload in parser.events:
        if kind == "h2":
            h_norm = normalize_key(payload)
            if "nedostupne produkty" in h_norm:
                section = "unavailable"
            elif "nahrad" in h_norm:
                section = "substitutions"
            elif "dalsie produkty" in h_norm or "dorucene produkty" in h_norm:
                section = "delivered"
            elif "zhrnutie platby" in h_norm or "platobne udaje" in h_norm:
                section = "payment"
            continue

        # kind == "row"
        cells: list[str] = payload
        if not cells:
            continue

        if section == "unavailable":
            # Očakávame napr. ['3', 'Kiwi ks', 'Nedostupné']
            if len(cells) >= 2 and cells[0].isdigit():
                qty = int(cells[0])
                name = cells[1]
                if normalize_key(name) != "produkt":
                    unavailable.append(
                        {
                            "qty": qty,
                            "product_name": name,
                            "status": cells[2] if len(cells) >= 3 else "Nedostupné",
                        }
                    )

        elif section == "substitutions":
            # Ak Tesco pošle tabuľku náhrad (počet, produkt, cena...)
            if len(cells) >= 2 and cells[0].isdigit():
                qty = int(cells[0])
                name = cells[1]
                if normalize_key(name) != "produkt":
                    unit_price = _parse_eur(cells[2]) if len(cells) >= 3 else None
                    total_price = _parse_eur(cells[3]) if len(cells) >= 4 else None
                    substitutions.append(
                        {
                            "qty": qty,
                            "product_name": name,
                            "unit_price_eur": unit_price,
                            "total_price_eur": total_price,
                            "raw_cells": cells,
                        }
                    )

        elif section == "delivered":
            # Kategória je 1-bunkový riadok typu ['Chladené'], ['Mrazené'], ['Ďalšie produkty']
            if len(cells) == 1:
                c_norm = normalize_key(cells[0])
                if c_norm in KNOWN_CATEGORIES:
                    current_category = cells[0]
                continue

            # Hlavička tabuľky: ['Počet', 'Produkt', 'Jednotkova cena', 'Celkom', 'Ušetrených']
            if normalize_key(cells[0]) == "pocet":
                continue

            # Riadok položky: ['2', 'Ovogal Farm Vajcia ... 10 ks', '3,19 €', '5,18 €', '-1,20 €']
            if len(cells) >= 4 and cells[0].isdigit():
                qty = int(cells[0])
                name = cells[1]
                unit_price = _parse_eur(cells[2])
                total_price = _parse_eur(cells[3])
                savings = _parse_eur(cells[4]) if len(cells) >= 5 else None
                pack_qty, pack_unit = extract_pack_quantity(name, qty)
                delivered.append(
                    {
                        "qty": qty,
                        "product_name": name,
                        "category": current_category or "Ostatné",
                        "unit_price_eur": unit_price,
                        "total_price_eur": total_price,
                        "savings_eur": savings,
                        "parsed_qty": pack_qty,
                        "parsed_unit": pack_unit,
                    }
                )

    return {
        "order_number": order_number,
        "delivery_date": delivery_date,
        "delivery_slot": slot_m.group(1) if slot_m else None,
        "total_eur": round(float(total_m.group(1).replace(",", ".")), 2) if total_m else None,
        "savings_eur": round(float(savings_m.group(1).replace(",", ".")), 2) if savings_m else None,
        "substitutions_declared": int(sub_m.group(1)) if sub_m else len(substitutions),
        "unavailable_declared": int(unavail_m.group(1)) if unavail_m else len(unavailable),
        "unavailable": unavailable,
        "substitutions": substitutions,
        "delivered": delivered,
        "parsed_at": datetime.now().isoformat(timespec="seconds"),
    }


def _tokens(text: str) -> set[str]:
    norm = normalize_key(text)
    # Odstráň čísla, váhy a krátke výplňové slová
    norm = re.sub(r"\b\d+(?:[.,]\d+)?\s*(?:kg|g|ml|l|ks|%|cm)?\b", " ", norm)
    words = [w for w in re.findall(r"[a-z]+", norm) if len(w) >= 3]
    stop = {
        "tesco", "volne", "volna", "cerstve", "sladkom", "naleve", "balenie",
        "rodinne", "max", "mini", "light", "original", "jemny", "biele", "biely",
        "polotucny", "polotucne", "odtucneny", "mrazeny", "mrazena", "konzervy",
        "zavarane", "zavarana",
    }
    return {w for w in words if w not in stop}


def _similarity_score(product_name: str, target_key: str, mapped_product_name: str = "") -> float:
    p_norm = normalize_key(product_name)
    k_norm = normalize_key(target_key)
    m_norm = normalize_key(mapped_product_name)

    if not p_norm:
        return 0.0
    if m_norm and (m_norm in p_norm or p_norm in m_norm):
        return 1.0
    if k_norm and k_norm in p_norm:
        return 0.92

    p_toks = _tokens(product_name)
    m_toks = _tokens(mapped_product_name) if mapped_product_name else set()
    k_toks = _tokens(target_key)

    best = 0.0
    for ref_toks in (m_toks, k_toks):
        if not ref_toks or not p_toks:
            continue
        inter = p_toks & ref_toks
        score = len(inter) / max(len(ref_toks), 1)
        # Prefix match bonus (napr. 'vajcia' vs 'vajce', 'paradajky' vs 'paradajka')
        if score < 0.5:
            prefix_hits = sum(
                1 for rt in ref_toks if any(pt[:4] == rt[:4] for pt in p_toks if len(pt) >= 4 and len(rt) >= 4)
            )
            score = max(score, prefix_hits / max(len(ref_toks), 1) * 0.85)
        best = max(best, score)
    return best


def _match_tesco_map_keys(product_name: str, tesco_map_items: dict[str, Any]) -> list[str]:
    p_norm = normalize_key(product_name)
    scored: list[tuple[float, str]] = []
    for key, entry in tesco_map_items.items():
        mapped_name = entry.get("product_name") or ""
        score = _similarity_score(product_name, key, mapped_name)
        for alias in entry.get("aliases") or []:
            a_norm = normalize_key(str(alias))
            if a_norm and (a_norm in p_norm or p_norm in a_norm):
                score = max(score, 0.96)
        if score >= 0.65:
            scored.append((score, key))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [k for _, k in scored]


def load_deliveries_history() -> list[dict[str, Any]]:
    if not DELIVERIES_HISTORY_PATH.exists():
        return []
    return json.loads(DELIVERIES_HISTORY_PATH.read_text(encoding="utf-8"))


def save_pending_delivery(preview: dict[str, Any]) -> None:
    PENDING_DELIVERY_PATH.parent.mkdir(parents=True, exist_ok=True)
    PENDING_DELIVERY_PATH.write_text(json.dumps(preview, ensure_ascii=False, indent=2), encoding="utf-8")


def load_pending_delivery() -> dict[str, Any] | None:
    if not PENDING_DELIVERY_PATH.exists():
        return None
    return json.loads(PENDING_DELIVERY_PATH.read_text(encoding="utf-8"))


def build_reconciliation_preview(
    parsed_order: dict[str, Any],
    client: MealieClient | None = None,
) -> dict[str, Any]:
    """
    Pripraví prehľad na schválenie používateľom:
    - chýbajúce / nahradené položky (nikdy automaticky neschválené)
    - návrhy na doplnenie virtuálnej špajze (pantry_updates)
    - záznamy cyklov spotrebného tovaru (household_cycles)
    - návrhy na odškrtnutie v Mealie 'Tesco Nákup' (mealie_checkoffs)
    """
    tesco_map = load_json_file(TESCO_MAP_PATH).get("items", {})
    pantry_cfg = load_json_file(PANTRY_CFG_PATH)
    staple_display = {
        normalize_key(x): x[:1].upper() + x[1:]
        for x in pantry_cfg.get("pantry_staples_check_stock", [])
    }
    staple_keys = set(staple_display.keys())
    inv = load_inventory()
    pantry_stock = inv.get("pantry_stock", {})

    # Načítaj nezaškrtnuté položky z Mealie (ak je dostupný klient)
    shopping_items: list[dict[str, Any]] = []
    mealie_error: str | None = None
    if client is not None:
        try:
            sl = client.get_shopping_list_by_name()
            detail = client.get_shopping_list_detail(sl["id"])
            for item in detail.get("listItems", []):
                if item.get("checked"):
                    continue
                food = item.get("food") or {}
                raw_name = food.get("name") or item.get("note") or item.get("display") or ""
                primary_name, _ = split_alt_text(raw_name)
                shopping_items.append(
                    {
                        "id": item["id"],
                        "key": normalize_key(primary_name),
                        "name": primary_name,
                        "display": item.get("display") or primary_name,
                        "raw_item": item,
                    }
                )
        except Exception as exc:
            mealie_error = str(exc)

    history = load_deliveries_history()
    already_confirmed = any(
        h.get("order_number") and h.get("order_number") == parsed_order.get("order_number")
        for h in history
    )

    pantry_updates: list[dict[str, Any]] = []
    pantry_seen: set[str] = set()
    household_updates: list[dict[str, Any]] = []
    household_seen: set[str] = set()
    mealie_checkoffs: list[dict[str, Any]] = []
    matched_mealie_ids: set[str] = set()

    for item in parsed_order.get("delivered", []):
        p_name = item["product_name"]
        p_norm = normalize_key(p_name)
        qty = int(item.get("qty") or 1)
        map_keys = _match_tesco_map_keys(p_name, tesco_map)

        # 1. Spotrebný tovar domácnosti (household_cycles) — nejde do potravinovej špajze
        is_household = False
        for kw, (display_hh, default_days) in HOUSEHOLD_KEYWORDS.items():
            if kw in p_norm or kw in map_keys:
                is_household = True
                hh_key = normalize_key(display_hh)
                if hh_key not in household_seen:
                    household_seen.add(hh_key)
                    household_updates.append(
                        {
                            "key": hh_key,
                            "name": display_hh,
                            "product_name": p_name,
                            "purchase_date": parsed_order.get("delivery_date"),
                            "default_interval_days": default_days,
                            "approved": True,
                        }
                    )

        # 2. Virtuálna špajza & chladnička — VŠETKY doručené potraviny z objednávky
        if not is_household:
            candidate_pantry_key: str | None = None
            # Priorita 1: už sledované v špajzi alebo trvanlivé základy
            for mk in map_keys:
                if mk in pantry_stock or mk in staple_keys:
                    candidate_pantry_key = mk
                    break
            if not candidate_pantry_key:
                for pk, pentry in pantry_stock.items():
                    if _similarity_score(p_name, pk, pentry.get("name", "")) >= 0.7:
                        candidate_pantry_key = pk
                        break
                    syns = DELIVERY_SYNONYMS.get(pk) or []
                    if any(syn and syn in p_norm for syn in syns):
                        candidate_pantry_key = pk
                        break
            # Priorita 2: akýkoľvek namapovaný Mealie kľúč z tesco_map.json
            if not candidate_pantry_key and map_keys:
                candidate_pantry_key = map_keys[0]
            # Priorita 3: čistý názov produktu z Tesco e-mailu (bez gramáže na konci)
            if not candidate_pantry_key:
                clean_label = re.sub(r"\s+\d+(?:[.,]\d+)?\s*(?:kg|g|ml|l|ks)\b.*$", "", p_name, flags=re.IGNORECASE).strip()
                candidate_pantry_key = normalize_key(clean_label or p_name)

            if candidate_pantry_key and candidate_pantry_key not in pantry_seen:
                existing = pantry_stock.get(candidate_pantry_key)
                add_qty = item.get("parsed_qty")
                add_unit = item.get("parsed_unit")

                # Fallback cez tesco_map package_size (napr. Tesco Ľadový šalát bez váhy v názve)
                if (add_qty is None or add_unit is None) and candidate_pantry_key in tesco_map:
                    t_entry = tesco_map[candidate_pantry_key]
                    if t_entry.get("package_size") and t_entry.get("package_unit"):
                        add_qty, add_unit = to_base_unit(
                            float(t_entry["package_size"]) * qty,
                            t_entry["package_unit"],
                        )
                # Posledný fallback: počet kusov z objednávky
                if add_qty is None or add_unit is None:
                    add_qty, add_unit = float(qty), "ks"

                # Ak už je v špajzi s inou jednotkou (napr. ks vs g), skús prepočet cez tesco_map
                if existing and existing.get("unit") != add_unit:
                    t_entry = tesco_map.get(candidate_pantry_key) or {}
                    if t_entry.get("package_size") and t_entry.get("package_unit"):
                        alt_qty, alt_unit = to_base_unit(float(t_entry["package_size"]) * qty, t_entry["package_unit"])
                        if alt_unit == existing.get("unit"):
                            add_qty, add_unit = alt_qty, alt_unit

                if not (existing and existing.get("unit") != add_unit):
                    pantry_seen.add(candidate_pantry_key)
                    cur_qty = int(round(float(existing.get("quantity", 0)))) if existing else 0
                    add_int = int(round(float(add_qty)))
                    is_staple = (existing is not None) or (candidate_pantry_key in staple_keys)
                    display_name = (
                        existing["name"]
                        if existing
                        else staple_display.get(
                            candidate_pantry_key,
                            re.sub(r"\s+\d+(?:[.,]\d+)?\s*(?:kg|g|ml|l|ks)\b.*$", "", p_name, flags=re.IGNORECASE).strip()
                            if candidate_pantry_key not in tesco_map
                            else candidate_pantry_key[:1].upper() + candidate_pantry_key[1:],
                        )
                    )
                    pantry_updates.append(
                        {
                            "key": candidate_pantry_key,
                            "name": display_name,
                            "product_name": p_name,
                            "add_qty": add_int,
                            "unit": add_unit,
                            "current_qty": cur_qty,
                            "new_qty": cur_qty + add_int,
                            "is_existing_pantry": existing is not None,
                            "low_threshold": existing.get("low_threshold") if existing else (None if is_staple else 0),
                            "approved": True,
                        }
                    )

        # 3. Párovanie na Mealie 'Tesco Nákup' (odškrtnutie doručených položiek)
        for s_item in shopping_items:
            if s_item["id"] in matched_mealie_ids:
                continue
            s_key = s_item["key"]
            score = 0.0
            if s_key in map_keys:
                score = 1.0
            else:
                # Skús synonymá (z DELIVERY_SYNONYMS aj používateľské aliases z tesco_map.json)
                dynamic_syns = list(DELIVERY_SYNONYMS.get(s_key, []))
                for tk, tentry in tesco_map.items():
                    t_aliases = [normalize_key(str(a)) for a in (tentry.get("aliases") or []) if str(a).strip()]
                    if s_key == tk or s_key in t_aliases:
                        dynamic_syns.extend([tk] + t_aliases)
                for syn in dynamic_syns:
                    if syn and (syn in p_norm or syn in map_keys):
                        score = 0.95
                        break
                # Dlhý ručný popis v Mealie (napr. "Toaletný papier – len 3-vrstvový...")
                if score < 0.65:
                    for kw in list(HOUSEHOLD_KEYWORDS.keys()) + list(DELIVERY_SYNONYMS.keys()):
                        if kw and kw in s_key:
                            candidates_kw = [kw] + list(DELIVERY_SYNONYMS.get(kw, []))
                            if any(c and (c in p_norm or c in map_keys) for c in candidates_kw):
                                score = 0.95
                                break
            if score < 0.65:
                mapped_name = (tesco_map.get(s_key) or {}).get("product_name", "")
                score = _similarity_score(p_name, s_key, mapped_name)
            if score >= 0.65:
                matched_mealie_ids.add(s_item["id"])
                mealie_checkoffs.append(
                    {
                        "mealie_item_id": s_item["id"],
                        "display": s_item["display"],
                        "key": s_key,
                        "matched_product": p_name,
                        "approved": True,
                    }
                )

    # 4. Položky v Mealie 'Tesco Nákup', ktoré sa nekupovali lebo sú už doma v špajzi
    #    alebo patria medzi vždy ignorované / nekupované (bulgur, ryžové chlebíky, rukola)
    ignore_keys = {normalize_key(x) for x in pantry_cfg.get("always_ignore_in_shopping", [])}
    never_buy_keys = {normalize_key(x) for x in pantry_cfg.get("never_buy_prefer_alt", {}).keys()} | {"rukola"}
    unavail_norms = [normalize_key(u["product_name"]) for u in parsed_order.get("unavailable", [])]

    for s_item in shopping_items:
        if s_item["id"] in matched_mealie_ids:
            continue
        s_key = s_item["key"]
        # Nikdy neodškrtávaj položku, ktorá bola v e-maile ako nedostupná
        if any(s_key in un or un in s_key for un in unavail_norms if un):
            continue

        reason: str | None = None
        if s_key in ignore_keys or s_key in never_buy_keys:
            reason = "nekupuje sa (pravidlo)"
        else:
            pantry_lookup_keys = [s_key] + DELIVERY_SYNONYMS.get(s_key, [])
            for pk in pantry_lookup_keys:
                stock = pantry_stock.get(pk)
                if stock and float(stock.get("quantity", 0)) > 0:
                    reason = f"máme v špajzi ({stock['quantity']} {stock['unit']})"
                    break

        if reason:
            matched_mealie_ids.add(s_item["id"])
            mealie_checkoffs.append(
                {
                    "mealie_item_id": s_item["id"],
                    "display": s_item["display"],
                    "key": s_key,
                    "matched_product": reason,
                    "approved": True,
                }
            )

    # Nedostupné položky (vždy len na upozornenie, neodškrtávajú sa)
    unavailable_review = []
    for u in parsed_order.get("unavailable", []):
        unavailable_review.append(
            {
                "qty": u["qty"],
                "product_name": u["product_name"],
                "status": u.get("status", "Nedostupné"),
            }
        )

    # Náhrady (predvolene approved=False -> vyžadujú výslovné potvrdenie)
    substitutions_review = []
    for s in parsed_order.get("substitutions", []):
        substitutions_review.append(
            {
                "qty": s["qty"],
                "product_name": s["product_name"],
                "unit_price_eur": s.get("unit_price_eur"),
                "total_price_eur": s.get("total_price_eur"),
                "approved": False,
            }
        )

    pantry_updates.sort(key=lambda u: (not u.get("is_existing_pantry", False), u.get("name", "")))

    return {
        "status": "already_confirmed" if already_confirmed else "pending_confirmation",
        "already_confirmed": already_confirmed,
        "mealie_error": mealie_error,
        "order": {
            "order_number": parsed_order.get("order_number"),
            "delivery_date": parsed_order.get("delivery_date"),
            "delivery_slot": parsed_order.get("delivery_slot"),
            "total_eur": parsed_order.get("total_eur"),
            "savings_eur": parsed_order.get("savings_eur"),
            "delivered_count": len(parsed_order.get("delivered", [])),
            "unavailable_count": len(unavailable_review),
            "substitutions_count": len(substitutions_review),
        },
        "unavailable": unavailable_review,
        "substitutions": substitutions_review,
        "pantry_updates": pantry_updates,
        "household_cycles": household_updates,
        "mealie_checkoffs": mealie_checkoffs,
        "delivered": parsed_order.get("delivered", []),
    }


def apply_reconciliation(
    confirm_payload: dict[str, Any],
    client: MealieClient | None = None,
) -> dict[str, Any]:
    """
    Aplikuje používateľom schválené zmeny z doručenia:
    - pripočíta schválené položky do virtuálnej špajze
    - zapíše schválené cykly spotrebného tovaru
    - odškrtne schválené položky v Mealie 'Tesco Nákup'
    - uloží objednávku do data/tesco_deliveries.json
    """
    inv = load_inventory()
    applied_pantry: list[dict[str, Any]] = []
    applied_household: list[dict[str, Any]] = []
    checked_off_mealie: list[str] = []
    mealie_errors: list[str] = []

    delivery_date = (confirm_payload.get("order") or {}).get("delivery_date") or date.today().isoformat()
    try:
        base_dt = date.fromisoformat(delivery_date)
    except ValueError:
        base_dt = date.today()

    for p in confirm_payload.get("pantry_updates", []):
        if not p.get("approved", False):
            continue
        add_qty = float(p.get("add_qty") or 0)
        if add_qty <= 0:
            continue
        shelf_days = estimate_shelf_life_days(p.get("key") or p.get("name") or "")
        exp_str = (base_dt + timedelta(days=shelf_days)).isoformat() if shelf_days else None
        updated = add_pantry_purchase(
            inv,
            p["name"],
            add_qty,
            p["unit"],
            low_threshold=p.get("low_threshold"),
            expires_at=exp_str,
        )
        applied_pantry.append(
            {
                "name": updated["name"],
                "added": int(round(add_qty)),
                "unit": updated["unit"],
                "new_quantity": updated["quantity"],
                "expires_at": updated.get("expires_at"),
            }
        )

    for h in confirm_payload.get("household_cycles", []):
        if not h.get("approved", False):
            continue
        entry = record_household_purchase(
            inv,
            h["name"],
            purchase_date=h.get("purchase_date") or delivery_date,
            default_interval_days=h.get("default_interval_days"),
        )
        applied_household.append({"name": entry["name"], "last_purchased": entry["last_purchased"]})

    if applied_pantry or applied_household:
        save_inventory(inv)
        export_for_ha(inv, write_smb=False)

    # Odškrtnutie schválených položiek v Mealie (+ automatické vyčistenie starých odškrtnutých > 24h)
    to_check = [c for c in confirm_payload.get("mealie_checkoffs", []) if c.get("approved", False)]
    cleaned_old_checked = 0
    if client is not None:
        try:
            cleaned_old_checked = clear_checked_shopping_items(client, older_than_hours=24)
        except Exception:
            pass
    if to_check and client is not None:
        try:
            sl = client.get_shopping_list_by_name()
            detail = client.get_shopping_list_detail(sl["id"])
            by_id = {it["id"]: it for it in detail.get("listItems", [])}
            for c in to_check:
                item_id = c.get("mealie_item_id")
                raw = by_id.get(item_id)
                if not raw or raw.get("checked"):
                    continue
                raw["checked"] = True
                client.update_shopping_item(item_id, raw)
                checked_off_mealie.append(c.get("display") or item_id)
        except Exception as exc:
            mealie_errors.append(str(exc))

    # Zapíš do histórie doručení
    order_meta = confirm_payload.get("order") or {}
    history = load_deliveries_history()
    order_no = order_meta.get("order_number")
    history = [h for h in history if h.get("order_number") != order_no]
    history.append(
        {
            "order_number": order_no,
            "delivery_date": delivery_date,
            "total_eur": order_meta.get("total_eur"),
            "confirmed_at": datetime.now().isoformat(timespec="seconds"),
            "applied_pantry": applied_pantry,
            "applied_household": applied_household,
            "checked_off_count": len(checked_off_mealie),
            "unavailable": confirm_payload.get("unavailable", []),
        }
    )
    DELIVERIES_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    DELIVERIES_HISTORY_PATH.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")

    # Označ pending súbor ako potvrdený
    confirm_payload["status"] = "confirmed"
    confirm_payload["already_confirmed"] = True
    save_pending_delivery(confirm_payload)

    ha_refreshed = _trigger_ha_entity_refresh()

    return {
        "ok": True,
        "order_number": order_no,
        "applied_pantry": applied_pantry,
        "applied_household": applied_household,
        "checked_off_mealie": checked_off_mealie,
        "cleaned_old_checked": cleaned_old_checked,
        "mealie_errors": mealie_errors,
        "ha_refreshed": ha_refreshed,
    }


def clear_checked_shopping_items(
    client: MealieClient,
    older_than_hours: int = 24,
) -> int:
    """
    Zmaže odškrtnuté (checked=True) položky v Mealie zozname 'Tesco Nákup'.
    - older_than_hours=24: zmaže len staršie než 24 h (dnešné ešte ostávajú viditeľné na kontrolu)
    - older_than_hours=0: zmaže všetky aktuálne odškrtnuté položky naraz
    """
    sl = client.get_shopping_list_by_name()
    detail = client.get_shopping_list_detail(sl["id"])
    now_ts = datetime.now().timestamp()
    deleted = 0

    for item in detail.get("listItems", []):
        if not item.get("checked"):
            continue
        if older_than_hours > 0:
            upd = item.get("updatedAt") or item.get("createdAt")
            if upd:
                try:
                    dt = datetime.fromisoformat(str(upd).replace("Z", "+00:00"))
                    age_hours = (now_ts - dt.timestamp()) / 3600.0
                    if age_hours < older_than_hours:
                        continue
                except ValueError:
                    pass
        client.delete_shopping_item(item["id"])
        deleted += 1

    if deleted > 0:
        _trigger_ha_entity_refresh()
    return deleted


def _trigger_ha_entity_refresh() -> bool:
    """Ak je v .env nastavené HA_URL + HA_TOKEN, okamžite obnoví sensor.spajza_zasoby a Mealie zoznam v HA."""
    import urllib.request

    load_env()
    ha_url = os.environ.get("HA_URL", "").strip().rstrip("/")
    ha_token = os.environ.get("HA_TOKEN", "").strip()
    if not ha_url or not ha_token:
        return False
    try:
        req = urllib.request.Request(
            f"{ha_url}/api/services/homeassistant/update_entity",
            data=json.dumps(
                {
                    "entity_id": [
                        "sensor.spajza_zasoby",
                        "sensor.spajza_spotreba_upozornenie",
                        "todo.kuchyna_mealie_tesco_nakup",
                        "calendar.mealie_ranajky",
                        "calendar.mealie_obed",
                        "calendar.mealie_vecera",
                        "sensor.jedlo_ranajky",
                        "sensor.jedlo_obed",
                        "sensor.jedlo_vecera",
                    ]
                }
            ).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {ha_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    decoded = []
    for text, charset in parts:
        if isinstance(text, bytes):
            decoded.append(text.decode(charset or "utf-8", errors="replace"))
        else:
            decoded.append(text)
    return "".join(decoded)


def fetch_latest_tesco_email_imap() -> dict[str, Any]:
    """
    Na vyžiadanie (1 klik v UI, bez poolingu) stiahne najnovší Tesco e-mail
    'Zhrnutie objednávky' cez Gmail IMAP (imap.gmail.com:993).
    Vyžaduje GMAIL_IMAP_USER a GMAIL_IMAP_APP_PASSWORD v .env.
    """
    load_env()
    user = os.environ.get("GMAIL_IMAP_USER", "").strip()
    app_password = os.environ.get("GMAIL_IMAP_APP_PASSWORD", "").strip()
    folder = os.environ.get("GMAIL_IMAP_FOLDER", "Nakupy/Tesco").strip()

    if not user or not app_password:
        raise ValueError(
            "Chýba GMAIL_IMAP_USER alebo GMAIL_IMAP_APP_PASSWORD v .env "
            "(Google App Password pre jednorazové načítanie e-mailu na klik)."
        )

    mail = imaplib.IMAP4_SSL("imap.gmail.com", 993)
    try:
        mail.login(user, app_password)
        status, _ = mail.select(f'"{folder}"', readonly=True)
        if status != "OK":
            mail.select("INBOX", readonly=True)

        # Hľadaj e-maily od no-reply@mail.tesco.com
        status, data = mail.search(None, 'FROM "no-reply@mail.tesco.com"')
        if status != "OK" or not data or not data[0]:
            raise FileNotFoundError("V priečinku sa nenašiel žiadny e-mail od no-reply@mail.tesco.com.")

        ids = data[0].split()
        # Prejdi od najnovšieho a nájdi 'Zhrnutie objednávky'
        for msg_id in reversed(ids[-15:]):
            status, msg_data = mail.fetch(msg_id, "(RFC822)")
            if status != "OK" or not msg_data or not msg_data[0]:
                continue
            raw_bytes = msg_data[0][1]
            if not isinstance(raw_bytes, bytes):
                continue
            msg = email.message_from_bytes(raw_bytes)
            subject = _decode_mime_header(msg.get("Subject"))
            if "zhrnutie" not in normalize_key(subject):
                continue

            html_body = ""
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type() == "text/html":
                        payload = part.get_payload(decode=True)
                        if payload:
                            charset = part.get_content_charset() or "utf-8"
                            html_body = payload.decode(charset, errors="replace")
                            break
            else:
                payload = msg.get_payload(decode=True)
                if payload:
                    charset = msg.get_content_charset() or "utf-8"
                    html_body = payload.decode(charset, errors="replace")

            if html_body:
                return {
                    "subject": subject,
                    "date": msg.get("Date"),
                    "html": html_body,
                }

        raise FileNotFoundError("Nenašiel sa žiadny e-mail s predmetom 'Zhrnutie objednávky'.")
    finally:
        try:
            mail.logout()
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Parser Tesco doručovacieho e-mailu.")
    parser.add_argument("--file", type=Path, help="Cesta k HTML súboru s Tesco e-mailom")
    parser.add_argument("--fetch-imap", action="store_true", help="Stiahni najnovší e-mail z Gmail IMAP")
    parser.add_argument("--with-mealie", action="store_true", help="Napáruj aj proti živému Mealie zoznamu")
    parser.add_argument("--save-pending", action="store_true", help="Ulož návrh do data/pending_delivery.json")
    args = parser.parse_args()

    if args.fetch_imap:
        fetched = fetch_latest_tesco_email_imap()
        html = fetched["html"]
    elif args.file:
        html = args.file.read_text(encoding="utf-8")
    else:
        print("Zadaj --file <cesta.html> alebo --fetch-imap", file=sys.stderr)
        return 1

    parsed = parse_tesco_delivery_html(html)
    client = MealieClient() if args.with_mealie else None
    preview = build_reconciliation_preview(parsed, client=client)

    if args.save_pending:
        save_pending_delivery(preview)

    print(json.dumps(preview, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
