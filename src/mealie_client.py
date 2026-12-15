"""
Mealie REST API klient (čistý Python 3.12 bez externých závislostí).
Používa lokálny .env súbor s MEALIE_URL a MEALIE_API_TOKEN.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_env(env_path: Path | None = None) -> dict[str, str]:
    """Načíta kľúč=hodnota z .env súboru bez potreby python-dotenv."""
    path = env_path or (PROJECT_ROOT / ".env")
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        values[key] = val
        os.environ.setdefault(key, val)
    return values


class MealieAPIError(RuntimeError):
    """Chyba pri komunikácii s Mealie REST API."""

    def __init__(self, status: int, url: str, body: str) -> None:
        super().__init__(f"Mealie API HTTP {status} pre {url}: {body[:300]}")
        self.status = status
        self.url = url
        self.body = body


class MealieClient:
    """Klient pre Mealie REST API (v2/v3)."""

    def __init__(
        self,
        base_url: str | None = None,
        api_token: str | None = None,
        timeout: int = 20,
    ) -> None:
        load_env()
        self.base_url = (base_url or os.environ.get("MEALIE_URL", "")).rstrip("/")
        self.api_token = api_token or os.environ.get("MEALIE_API_TOKEN", "")
        self.timeout = timeout

        if not self.base_url:
            raise ValueError("Chýba MEALIE_URL v .env súbore.")
        if not self.api_token or self.api_token == "SEM_VLOZ_TVOJ_MEALIE_API_TOKEN":
            raise ValueError(
                "Chýba platný MEALIE_API_TOKEN v .env súbore. "
                "Vygeneruj ho v Mealie: Profil -> Manage API Tokens."
            )

    def _request(
        self,
        method: str,
        endpoint: str,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | list[Any] | None = None,
    ) -> Any:
        url = f"{self.base_url}{endpoint}"
        if params:
            clean_params = {k: v for k, v in params.items() if v is not None}
            if clean_params:
                url = f"{url}?{urllib.parse.urlencode(clean_params)}"

        headers = {
            "Authorization": f"Bearer {self.api_token}",
            "Accept": "application/json",
        }
        data: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                if not raw:
                    return None
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise MealieAPIError(exc.code, url, body) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Nedá sa pripojiť na Mealie ({url}): {exc.reason}") from exc

    # ------------------------------------------------------------------
    # Používateľ & diagnostika
    # ------------------------------------------------------------------
    def get_self(self) -> dict[str, Any]:
        return self._request("GET", "/api/users/self")

    # ------------------------------------------------------------------
    # Recepty & potraviny
    # ------------------------------------------------------------------
    def get_recipes(self, per_page: int = 1000) -> list[dict[str, Any]]:
        res = self._request("GET", "/api/recipes", params={"perPage": per_page})
        return res.get("items", []) if isinstance(res, dict) else []

    def get_recipe(self, slug_or_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/recipes/{urllib.parse.quote(slug_or_id)}")

    def patch_recipe(self, slug: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", f"/api/recipes/{urllib.parse.quote(slug)}", payload=payload)

    def get_foods(self, per_page: int = 1000) -> list[dict[str, Any]]:
        res = self._request("GET", "/api/foods", params={"perPage": per_page})
        return res.get("items", []) if isinstance(res, dict) else []

    # ------------------------------------------------------------------
    # Jedálniček (Mealplans)
    # ------------------------------------------------------------------
    def get_mealplans(
        self,
        start_date: str | date,
        end_date: str | date,
        per_page: int = 200,
    ) -> list[dict[str, Any]]:
        s = start_date.isoformat() if isinstance(start_date, date) else start_date
        e = end_date.isoformat() if isinstance(end_date, date) else end_date
        res = self._request(
            "GET",
            "/api/households/mealplans",
            params={"start_date": s, "end_date": e, "perPage": per_page},
        )
        return res.get("items", []) if isinstance(res, dict) else []

    def create_mealplan(
        self,
        plan_date: str | date,
        entry_type: str,
        recipe_id: str | None = None,
        title: str = "",
        text: str = "",
        recipe_scale: float = 1.0,
    ) -> dict[str, Any]:
        d = plan_date.isoformat() if isinstance(plan_date, date) else plan_date
        payload: dict[str, Any] = {
            "date": d,
            "entryType": entry_type,
            "title": title,
            "text": text,
            "recipeScale": float(recipe_scale),
        }
        if recipe_id:
            payload["recipeId"] = recipe_id
        return self._request("POST", "/api/households/mealplans", payload=payload)

    def delete_mealplan(self, item_id: int | str) -> Any:
        return self._request("DELETE", f"/api/households/mealplans/{item_id}")

    # ------------------------------------------------------------------
    # Nákupné zoznamy (Shopping Lists)
    # ------------------------------------------------------------------
    def get_shopping_lists(self, per_page: int = 100) -> list[dict[str, Any]]:
        res = self._request(
            "GET",
            "/api/households/shopping/lists",
            params={"perPage": per_page},
        )
        return res.get("items", []) if isinstance(res, dict) else []

    def get_shopping_list_by_name(self, name: str | None = None) -> dict[str, Any]:
        target = (name or os.environ.get("MEALIE_SHOPPING_LIST_NAME", "Tesco Nákup")).strip().lower()
        lists = self.get_shopping_lists()
        for lst in lists:
            if (lst.get("name") or "").strip().lower() == target:
                return lst
        available = [lst.get("name") for lst in lists]
        raise ValueError(f"Nákupný zoznam '{target}' sa nenašiel. Dostupné: {available}")

    def get_shopping_list_detail(self, list_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/households/shopping/lists/{list_id}")

    def add_recipe_to_shopping_list(
        self,
        list_id: str,
        recipe_id: str,
        increment_quantity: float = 1.0,
    ) -> Any:
        """
        Pridá suroviny receptu do nákupného zoznamu bez toho, aby mazal existujúce
        alebo ručne pridané položky.
        """
        payload = {"recipeIncrementQuantity": increment_quantity}
        return self._request(
            "POST",
            f"/api/households/shopping/lists/{list_id}/recipe/{recipe_id}",
            payload=payload,
        )

    def add_shopping_item(
        self,
        list_id: str,
        note: str,
        quantity: float = 1.0,
        food_id: str | None = None,
        unit_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "shoppingListId": list_id,
            "note": note,
            "quantity": quantity,
            "checked": False,
            "isFood": bool(food_id),
        }
        if food_id:
            payload["foodId"] = food_id
        if unit_id:
            payload["unitId"] = unit_id
        return self._request("POST", "/api/households/shopping/items", payload=payload)

    def update_shopping_item(self, item_id: str, item_payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", f"/api/households/shopping/items/{item_id}", payload=item_payload)

    def delete_shopping_item(self, item_id: str) -> Any:
        return self._request("DELETE", f"/api/households/shopping/items/{item_id}")


def run_connection_test() -> int:
    try:
        client = MealieClient()
    except ValueError as exc:
        print(f"[CHYBA KONFIGURÁCIE] {exc}")
        return 1

    user = client.get_self()
    print(f"Pripojené k Mealie: {client.base_url}")
    print(f"Používateľ: {user.get('fullName') or user.get('username')} (household: {user.get('household')})")

    recipes = client.get_recipes()
    print(f"Počet receptov: {len(recipes)}")

    lists = client.get_shopping_lists()
    print("Nákupné zoznamy:")
    for lst in lists:
        detail = client.get_shopping_list_detail(lst["id"])
        items = detail.get("listItems", [])
        unchecked = [i for i in items if not i.get("checked")]
        print(f"  - {lst.get('name')} (id={lst.get('id')}): {len(unchecked)} nezaškrtnutých / {len(items)} spolu")

    today = date.today()
    recent = client.get_mealplans(today - timedelta(days=14), today + timedelta(days=14))
    print(f"Záznamy v jedálničku (-14 až +14 dní): {len(recent)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Mealie REST API klient")
    parser.add_argument("--test", action="store_true", help="Overí pripojenie k Mealie API")
    args = parser.parse_args()

    if args.test:
        return run_connection_test()
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
