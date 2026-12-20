"""
Ľahučký 24/7 HTTP API server + Web UI pre Mealie-Tesco (čistý Python 3.12, bez externých balíkov).

Beží v Dockeri na Proxmoxe (alebo lokálne na test) na porte 8765:
- GET  /                         -> Web UI pre Home Assistant Bubble Card pop-up (Plánovač, Špajza, Tesco mapa)
- GET  /api/ha-inventory         -> Živý JSON pre HA rest senzor (sensor.spajza_zasoby)
- GET  /api/inventory            -> Celý stav špajze
- POST /api/inventory/update     -> Úprava / pridanie položky v špajzi
- POST /api/inventory/delete     -> Odstránenie položky zo špajze
- GET  /api/draft-plan           -> Aktuálny návrh 8-dňového plánu
- POST /api/plan/propose         -> Vygeneruje nový 8-dňový návrh
- POST /api/plan/swap            -> Vymení 1 blok v návrhu za iný vhodný recept
- POST /api/plan/apply           -> Zapíše návrh do Mealie (s recipeScale) + voliteľne do Tesco Nákup
- GET  /api/tesco-map            -> Zoznam mapovaných Tesco produktov
- POST /api/tesco-map/update     -> Uloží / upraví produkt v tesco_map.json
- GET  /api/cart-plan            -> Vygeneruje aktuálny tesco_cart_plan.json pre Chrome rozšírenie
- POST /api/nutrition/recalc     -> Prepočíta a zapíše kalórie do Mealie
"""

from __future__ import annotations

import io
import json
import os
import random
import sys
import threading
import time
import traceback
import urllib.request
import zipfile
from datetime import date, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from inventory import (
    apply_daily_consumption,
    build_ha_payload,
    estimate_shelf_life_days,
    export_for_ha,
    freeze_pantry_item,
    load_inventory,
    normalize_key,
    save_inventory,
    set_pantry_stock,
)
from live_plan import (
    apply_shift_meal,
    apply_smart_reorder,
    auto_deduct_past_meals,
    get_live_mealplan,
    mark_meal_eaten,
    preview_shift_meal,
    preview_smart_reorder,
)
from mealie_client import MealieClient, PROJECT_ROOT, load_env
from nutrition_calc import apply_nutrition, calculate_all, extract_recipes
from planner import (
    DEFAULT_DRAFT_PATH,
    apply_plan,
    is_excluded_recipe,
    is_weekend_only_recipe,
    load_rules,
    propose_plan,
    weighted_sample_without_replacement,
)
from shopping_prep import TESCO_MAP_PATH, build_cart_plan
from tesco_email import (
    _trigger_ha_entity_refresh,
    apply_reconciliation,
    build_reconciliation_preview,
    clear_checked_shopping_items,
    fetch_latest_tesco_email_imap,
    load_deliveries_history,
    load_pending_delivery,
    parse_tesco_delivery_html,
    save_pending_delivery,
)

WEB_INDEX_PATH = PROJECT_ROOT / "web" / "index.html"


def _backfill_expiries(inv: dict[str, Any]) -> bool:
    """Doplní odhadovaný dátum spotreby pre čerstvé položky, ktoré ho ešte nemajú (napr. z posledného nákupu)."""
    changed = False
    for key, item in inv.get("pantry_stock", {}).items():
        if item.get("expires_at") or item.get("frozen"):
            continue
        if float(item.get("quantity", 0)) <= 0:
            continue
        shelf = estimate_shelf_life_days(key)
        if not shelf:
            continue
        base_str = item.get("last_updated") or date.today().isoformat()
        try:
            item["expires_at"] = (date.fromisoformat(base_str) + timedelta(days=shelf)).isoformat()
            changed = True
        except ValueError:
            pass
    return changed


def _load_tesco_map() -> dict[str, Any]:
    if not TESCO_MAP_PATH.exists():
        return {"description": "Tesco mapovanie", "items": {}}
    return json.loads(TESCO_MAP_PATH.read_text(encoding="utf-8"))


def _save_tesco_map(data: dict[str, Any]) -> None:
    TESCO_MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
    TESCO_MAP_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _swap_block_in_draft(entry_type: str, block_index: float) -> dict[str, Any]:
    if not DEFAULT_DRAFT_PATH.exists():
        raise FileNotFoundError("Najprv vygeneruj návrh plánu.")

    draft = json.loads(DEFAULT_DRAFT_PATH.read_text(encoding="utf-8"))
    rules = load_rules()
    client = MealieClient()
    all_recipes = client.get_recipes()

    target_block = next(
        (
            b
            for b in draft.get("blocks", [])
            if b.get("entry_type") == entry_type and float(b.get("block_index", -1)) == float(block_index)
        ),
        None,
    )
    if not target_block:
        raise ValueError(f"Blok {entry_type} #{block_index} sa nenašiel.")

    slot_cfg = next((s for s in rules["slots"] if s["entry_type"] == entry_type), None)
    cat_key = (slot_cfg["category_name"] if slot_cfg else "").strip().lower()

    block_dates = [date.fromisoformat(d["date"]) for d in target_block["days"]]
    is_weekend = any(d.weekday() in (5, 6) for d in block_dates)
    used_ids = {b.get("recipe_id") for b in draft.get("blocks", []) if b.get("recipe_id")}

    candidates = []
    for r in all_recipes:
        cats = [(c.get("name") or "").strip().lower() for c in (r.get("recipeCategory") or [])]
        if cat_key in cats and not is_excluded_recipe(r, rules):
            if is_weekend or not is_weekend_only_recipe(r, rules):
                if r["id"] not in used_ids:
                    candidates.append(r)

    if not candidates:
        raise ValueError("Žiadny ďalší voľný recept v tejto kategórii.")

    rng = random.Random()
    picked = weighted_sample_without_replacement(candidates, rules, rng)[0]
    servings = float(picked.get("recipeServings") or 1.0) or 1.0
    target_block["recipe_id"] = picked["id"]
    target_block["recipe_slug"] = picked["slug"]
    target_block["recipe_name"] = picked["name"]
    target_block["recipe_servings"] = servings
    target_block["shopping_scale_factor"] = round(float(target_block["total_portions"]) / servings, 2)

    DEFAULT_DRAFT_PATH.write_text(json.dumps(draft, ensure_ascii=False, indent=2), encoding="utf-8")
    return draft


class MealieTescoHandler(BaseHTTPRequestHandler):
    server_version = "MealieTesco/1.0"

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str, status: int = HTTPStatus.OK) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw) if raw.strip() else {}

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                if not WEB_INDEX_PATH.exists():
                    self._send_html("<h1>Chýba web/index.html</h1>", HTTPStatus.NOT_FOUND)
                    return
                self._send_html(WEB_INDEX_PATH.read_text(encoding="utf-8"))
                return

            if path == "/api/health":
                self._send_json({"status": "ok"})
                return

            if path == "/api/version":
                manifest_path = PROJECT_ROOT / "chrome-extension" / "manifest.json"
                ext_ver = "0.0.0"
                if manifest_path.exists():
                    ext_ver = json.loads(manifest_path.read_text(encoding="utf-8")).get("version", "0.0.0")
                self._send_json({"extension_version": ext_ver})
                return

            if path == "/api/ha-inventory":
                inv = load_inventory()
                changed = apply_daily_consumption(inv) or _backfill_expiries(inv)
                try:
                    if auto_deduct_past_meals(MealieClient(), inv, hours_threshold=48):
                        changed = True
                except Exception:
                    pass
                if changed:
                    save_inventory(inv)
                payload = build_ha_payload(inv)
                try:
                    pending = load_pending_delivery()
                    if (
                        pending
                        and pending.get("status") == "pending_confirmation"
                        and not pending.get("already_confirmed")
                    ):
                        ord_info = pending.get("order") or {}
                        payload["pending_delivery"] = {
                            "order_number": ord_info.get("order_number"),
                            "delivery_date": ord_info.get("delivery_date"),
                            "substitutions_count": int(ord_info.get("substitutions_count") or 0),
                            "unavailable_count": int(ord_info.get("unavailable_count") or 0),
                        }
                    else:
                        payload["pending_delivery"] = None
                except Exception:
                    payload["pending_delivery"] = None
                self._send_json(payload)
                return

            if path == "/api/inventory":
                inv = load_inventory()
                changed = apply_daily_consumption(inv) or _backfill_expiries(inv)
                try:
                    if auto_deduct_past_meals(MealieClient(), inv, hours_threshold=48):
                        changed = True
                except Exception:
                    pass
                if changed:
                    save_inventory(inv)
                self._send_json(inv)
                return

            if path == "/api/live-plan":
                client = MealieClient()
                self._send_json(get_live_mealplan(client, days=10))
                return

            if path == "/api/draft-plan":
                if not DEFAULT_DRAFT_PATH.exists():
                    self._send_json({"blocks": []})
                    return
                self._send_json(json.loads(DEFAULT_DRAFT_PATH.read_text(encoding="utf-8")))
                return

            if path == "/api/tesco-map":
                self._send_json(_load_tesco_map())
                return

            if path == "/api/cart-plan":
                client = MealieClient()
                plan = build_cart_plan(client)
                self._send_json(plan)
                return

            if path == "/api/tesco-delivery/pending":
                self._send_json(
                    {
                        "pending": load_pending_delivery(),
                        "history": load_deliveries_history()[-5:][::-1],
                    }
                )
                return

            if path == "/api/extension.zip":
                ext_dir = PROJECT_ROOT / "chrome-extension"
                if not ext_dir.exists():
                    self._send_json({"error": "Priečinok chrome-extension neexistuje"}, HTTPStatus.NOT_FOUND)
                    return
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                    for fpath in sorted(ext_dir.rglob("*")):
                        if fpath.is_file():
                            zf.write(fpath, fpath.relative_to(ext_dir))
                payload = buf.getvalue()
                self.send_response(HTTPStatus.OK)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", 'attachment; filename="mealie-planovac-extension.zip"')
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            self._send_json({"error": f"Neznámy endpoint: {path}"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            traceback.print_exc()
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()

            if path == "/api/inventory/update":
                inv = load_inventory()
                apply_daily_consumption(inv)
                name = (body.get("name") or "").strip()
                if not name:
                    self._send_json({"error": "Chýba názov položky"}, HTTPStatus.BAD_REQUEST)
                    return
                qty = float(body.get("quantity", 0))
                unit = (body.get("unit") or "g").strip()
                low = body.get("low_threshold")
                daily = body.get("daily_consumption")
                frozen = body.get("frozen")
                expires_at = body.get("expires_at")
                is_frozen = bool(frozen) if frozen is not None else None
                if is_frozen and not expires_at:
                    expires_at = (date.today() + timedelta(days=60)).isoformat()
                set_pantry_stock(
                    inv,
                    name,
                    qty,
                    unit,
                    low_threshold=float(low) if low not in (None, "") else None,
                    daily_consumption=int(daily) if daily not in (None, "") else None,
                    expires_at=expires_at,
                    frozen=is_frozen,
                )
                save_inventory(inv)
                export_for_ha(inv, write_smb=False)
                _trigger_ha_entity_refresh()
                self._send_json({"ok": True, "inventory": inv})
                return

            if path == "/api/inventory/delete":
                inv = load_inventory()
                key = normalize_key(body.get("key") or body.get("name") or "")
                inv.get("pantry_stock", {}).pop(key, None)
                save_inventory(inv)
                export_for_ha(inv, write_smb=False)
                self._send_json({"ok": True, "inventory": inv})
                return

            if path == "/api/inventory/freeze":
                inv = load_inventory()
                key = body.get("key") or body.get("name") or ""
                amount_raw = body.get("amount")
                amount = float(amount_raw) if amount_raw not in (None, "") else None
                consume_rest = bool(body.get("consume_rest", True))
                updated = freeze_pantry_item(inv, key, amount=amount, consume_rest=consume_rest)
                if not updated:
                    self._send_json({"error": "Položka sa v špajzi nenašla alebo množstvo je 0."}, HTTPStatus.NOT_FOUND)
                    return
                save_inventory(inv)
                export_for_ha(inv, write_smb=False)
                _trigger_ha_entity_refresh()
                self._send_json({"ok": True, "item": updated})
                return

            if path == "/api/inventory/consume":
                inv = load_inventory()
                key = normalize_key(body.get("key") or body.get("name") or "")
                item = inv.get("pantry_stock", {}).get(key)
                if not item:
                    self._send_json({"error": "Položka sa v špajzi nenašla."}, HTTPStatus.NOT_FOUND)
                    return
                if int(item.get("low_threshold", 0)) == 0:
                    inv["pantry_stock"].pop(key, None)
                else:
                    item["quantity"] = 0
                    item.pop("expires_at", None)
                    item.pop("frozen", None)
                    item["last_updated"] = date.today().isoformat()
                save_inventory(inv)
                export_for_ha(inv, write_smb=False)
                _trigger_ha_entity_refresh()
                self._send_json({"ok": True})
                return

            if path == "/api/live-plan/mark-eaten":
                client = MealieClient()
                slug = (body.get("recipe_slug") or "").strip()
                if not slug:
                    self._send_json({"error": "Chýba recipe_slug."}, HTTPStatus.BAD_REQUEST)
                    return
                res = mark_meal_eaten(client, slug, float(body.get("recipe_scale") or 1.0))
                self._send_json(res)
                return

            if path == "/api/live-plan/shift-preview":
                client = MealieClient()
                res = preview_shift_meal(
                    client,
                    start_date_str=body["date"],
                    entry_type=body["entry_type"],
                    shift_days=int(body.get("shift_days") or 1),
                    mode=body.get("mode") or "both",
                )
                self._send_json(res)
                return

            if path == "/api/live-plan/shift-apply":
                client = MealieClient()
                res = apply_shift_meal(
                    client,
                    start_date_str=body["date"],
                    entry_type=body["entry_type"],
                    shift_days=int(body.get("shift_days") or 1),
                    mode=body.get("mode") or "both",
                    skip_note=(body.get("skip_note") or "Mimo plánu").strip(),
                )
                self._send_json(res)
                return

            if path == "/api/live-plan/optimize-preview":
                client = MealieClient()
                self._send_json(preview_smart_reorder(client, days=int(body.get("days") or 10)))
                return

            if path == "/api/live-plan/optimize-apply":
                client = MealieClient()
                self._send_json(apply_smart_reorder(client, days=int(body.get("days") or 10)))
                return

            if path == "/api/plan/propose":
                client = MealieClient()
                start_str = body.get("start_date")
                start_dt = date.fromisoformat(start_str) if start_str else (date.today() + timedelta(days=1))
                days = int(body.get("days") or 8)
                draft = propose_plan(client, start_date=start_dt, days=days)
                self._send_json({"ok": True, "draft": draft})
                return

            if path == "/api/plan/swap":
                entry_type = body.get("entry_type")
                block_index = body.get("block_index")
                draft = _swap_block_in_draft(entry_type, block_index)
                self._send_json({"ok": True, "draft": draft})
                return

            if path == "/api/plan/apply":
                client = MealieClient()
                push_shopping = bool(body.get("push_shopping", True))
                overwrite = bool(body.get("overwrite", True))
                if push_shopping:
                    try:
                        clear_checked_shopping_items(client, older_than_hours=24)
                    except Exception:
                        pass
                apply_plan(client, push_shopping=push_shopping, overwrite=overwrite)
                self._send_json({"ok": True})
                return

            if path == "/api/mealie/clear-checked":
                client = MealieClient()
                hours = int(body.get("older_than_hours", 0))
                deleted = clear_checked_shopping_items(client, older_than_hours=hours)
                self._send_json({"ok": True, "deleted": deleted})
                return

            if path == "/api/tesco-map/update":
                data = _load_tesco_map()
                key = normalize_key(body.get("key") or body.get("name") or "")
                if not key:
                    self._send_json({"error": "Chýba kľúč položky"}, HTTPStatus.BAD_REQUEST)
                    return
                entry = data.setdefault("items", {}).get(key, {})
                for field in (
                    "product_name",
                    "tesco_url",
                    "alt_tesco_url",
                    "search_query",
                    "mode",
                    "package_size",
                    "package_unit",
                    "skip_if_out_of_stock",
                    "must_include_any",
                    "must_exclude",
                    "aliases",
                ):
                    if field in body:
                        entry[field] = body[field]
                data["items"][key] = entry
                _save_tesco_map(data)
                self._send_json({"ok": True, "key": key, "entry": entry})
                return

            if path == "/api/nutrition/recalc":
                client = MealieClient()
                recipes = extract_recipes(client)
                report = calculate_all(recipes)
                apply_nutrition(client, report)
                self._send_json(
                    {
                        "ok": True,
                        "total_recipes": report["total_recipes"],
                        "missing_foods": report["missing_foods"],
                    }
                )
                return

            if path == "/api/tesco-delivery/auto-check":
                result = run_daily_maintenance()
                self._send_json({"ok": True, **result})
                return

            if path == "/api/tesco-delivery/fetch-imap":
                fetched = fetch_latest_tesco_email_imap()
                parsed = parse_tesco_delivery_html(fetched["html"])
                try:
                    client = MealieClient()
                except Exception:
                    client = None
                preview = build_reconciliation_preview(parsed, client=client)
                save_pending_delivery(preview)
                self._send_json({"ok": True, "subject": fetched.get("subject"), "preview": preview})
                return

            if path == "/api/tesco-delivery/ingest":
                html_content = (body.get("html") or "").strip()
                if not html_content:
                    self._send_json({"error": "Chýba HTML obsah Tesco e-mailu."}, HTTPStatus.BAD_REQUEST)
                    return
                parsed = parse_tesco_delivery_html(html_content)
                try:
                    client = MealieClient()
                except Exception:
                    client = None
                preview = build_reconciliation_preview(parsed, client=client)
                save_pending_delivery(preview)
                self._send_json({"ok": True, "preview": preview})
                return

            if path == "/api/tesco-delivery/confirm":
                payload = body.get("preview") or body
                if not payload or not payload.get("order"):
                    self._send_json({"error": "Chýbajú údaje objednávky na potvrdenie."}, HTTPStatus.BAD_REQUEST)
                    return
                try:
                    client = MealieClient()
                except Exception:
                    client = None
                result = apply_reconciliation(payload, client=client)
                self._send_json(result)
                return

            self._send_json({"error": f"Neznámy endpoint: {path}"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            traceback.print_exc()
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def log_message(self, format: str, *args: Any) -> None:
        sys.stdout.write(f"[MealieTesco] {self.address_string()} - {format % args}\n")
        sys.stdout.flush()


def _notify_ha(title: str, message: str, url: str = "https://planovac.tyvymysli.eu/?tab=delivery") -> bool:
    """Pošle info/upozornenie cez Home Assistant (persistent_notification + mobilná notifikácia ak je nastavená)."""
    load_env()
    ha_url = os.environ.get("HA_URL", "").strip().rstrip("/")
    ha_token = os.environ.get("HA_TOKEN", "").strip()
    if not ha_url or not ha_token:
        return False

    headers = {
        "Authorization": f"Bearer {ha_token}",
        "Content-Type": "application/json",
    }
    ok = False
    # 1. Trvalá notifikácia v HA
    try:
        req = urllib.request.Request(
            f"{ha_url}/api/services/persistent_notification/create",
            data=json.dumps(
                {
                    "notification_id": "mealie_tesco_delivery",
                    "title": title,
                    "message": f"{message}\n\n[Otvoriť Doručenie]({url})",
                }
            ).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            ok = 200 <= resp.status < 300
    except Exception:
        pass

    # 2. Voliteľná mobilná notifikácia (default notify/obaja — rovnako ako práčka)
    notify_svc = os.environ.get("HA_NOTIFY_SERVICE", "notify/obaja").strip().lstrip("/")
    if "/" in notify_svc:
        try:
            req = urllib.request.Request(
                f"{ha_url}/api/services/{notify_svc}",
                data=json.dumps(
                    {
                        "title": title,
                        "message": message,
                        "data": {"clickAction": url, "url": url},
                    }
                ).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                ok = ok or (200 <= resp.status < 300)
        except Exception:
            pass
    return ok


def run_daily_maintenance() -> dict[str, Any]:
    """
    Denná automatická údržba (Možnosť B):
    1. Vyčistí odškrtnuté položky v Mealie 'Tesco Nákup' staršie než 24 h.
    2. Skontroluje Gmail IMAP (Nakupy/Tesco) na nový e-mail o doručení:
       - ak už bol potvrdený -> nerobí nič
       - ak má 0 zámen a 0 nedodaných -> automaticky potvrdí (špajza + Mealie) a pošle info notifikáciu
       - ak má >= 1 zámenu alebo nedodanú -> NEPOTVRDÍ, uloží náhľad a pošle upozornenie na ručnú kontrolu
    """
    summary: dict[str, Any] = {
        "ran_at": datetime.now().isoformat(timespec="seconds"),
        "cleaned_old_checked": 0,
        "delivery_status": "skipped",
    }
    client: MealieClient | None = None
    try:
        client = MealieClient()
        deleted = clear_checked_shopping_items(client, older_than_hours=24)
        summary["cleaned_old_checked"] = deleted
        if deleted:
            print(f"[AutoCheck] Vyčistených starých odškrtnutých položiek (>24h): {deleted}")
    except Exception as exc:
        summary["cleanup_error"] = str(exc)
        print(f"[AutoCheck] Chyba pri čistení Mealie: {exc}")

    # Kontrola Gmail IMAP
    try:
        fetched = fetch_latest_tesco_email_imap()
        parsed = parse_tesco_delivery_html(fetched["html"])
        preview = build_reconciliation_preview(parsed, client=client)
        order = preview.get("order") or {}
        order_num = order.get("order_number") or "?"
        unavail = int(order.get("unavailable_count") or 0)
        subs = int(order.get("substitutions_count") or 0)

        if preview.get("already_confirmed"):
            summary["delivery_status"] = "already_confirmed"
            summary["order_number"] = order_num
            return summary

        if unavail == 0 and subs == 0:
            result = apply_reconciliation(preview, client=client)
            added_cnt = len(result.get("applied_pantry") or [])
            checked_cnt = len(result.get("checked_off_mealie") or [])
            summary["delivery_status"] = "auto_confirmed"
            summary["order_number"] = order_num
            summary["applied_pantry"] = added_cnt
            summary["checked_off_mealie"] = checked_cnt
            msg = f"Objednávka {order_num} bez zámen a nedodaných: +{added_cnt} položiek do špajze, {checked_cnt} odškrtnutých v Mealie."
            print(f"[AutoCheck] {msg}")
            _notify_ha("✅ Tesco nákup spracovaný", msg)
        else:
            save_pending_delivery(preview)
            summary["delivery_status"] = "needs_review"
            summary["order_number"] = order_num
            summary["unavailable_count"] = unavail
            summary["substitutions_count"] = subs
            msg = f"Objednávka {order_num}: {subs} zámen, {unavail} nedodaných položiek. Skontroluj a potvrď v karte Doručenie."
            print(f"[AutoCheck] {msg}")
            _notify_ha("⚠️ Tesco nákup na kontrolu", msg)
    except Exception as exc:
        summary["delivery_status"] = "imap_error"
        summary["delivery_error"] = str(exc)
        print(f"[AutoCheck] IMAP kontrola preskočená / chyba: {exc}")

    return summary


def _daily_scheduler_loop() -> None:
    """Spúšťa run_daily_maintenance() 1× denne (default o 19:00 alebo prvá dostupná kontrola po 19:00)."""
    target_hour = int(os.environ.get("DAILY_CHECK_HOUR", "19"))
    last_run_date: str | None = None
    # Krátke oneskorenie po štarte servera
    time.sleep(20)
    while True:
        try:
            now = datetime.now()
            today_str = now.date().isoformat()
            if last_run_date != today_str and now.hour >= target_hour:
                print(f"[AutoCheck] Spúšťam dennú údržbu pre {today_str} ({now.strftime('%H:%M')})…")
                run_daily_maintenance()
                last_run_date = today_str
        except Exception as exc:
            print(f"[AutoCheck] Neočakávaná chyba plánovača: {exc}")
        time.sleep(900)  # kontrola každých 15 minút


def main() -> None:
    load_env()
    host = os.environ.get("SERVER_HOST", "0.0.0.0")
    port = int(os.environ.get("SERVER_PORT", "8765"))
    t = threading.Thread(target=_daily_scheduler_loop, name="daily-auto-check", daemon=True)
    t.start()
    httpd = ThreadingHTTPServer((host, port), MealieTescoHandler)
    print(f"Mealie-Tesco server beží na http://{host}:{port} (denná kontrola o {os.environ.get('DAILY_CHECK_HOUR', '19')}:00)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nServer zastavený.")


if __name__ == "__main__":
    main()
