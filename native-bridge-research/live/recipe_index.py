#!/usr/bin/env python3
"""Which crafting recipes an item takes part in, in both directions.

`recipes.json` is the 782-row catalog built offline from the game's
`ItemCombos.txt`.  Each row lists the objects that go in (`objects`, either a
Stats id or a crafting category such as "Any Water Source") and what comes out
(`results`).  This module turns that into two lookups -- item as material, item
as result -- and renders one recipe as the short formula the page shows.

The rules that matter for display:

  * a category ingredient ("FoodVoidwokenFish", "Any Cutting Tool") is shown by
    its own name, never resolved to a concrete item;
  * the station is only mentioned when a recipe needs one;
  * nothing is invented for an item that appears in no recipe: the caller gets
    an empty answer and the page shows no recipe block at all.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

BASE = Path.home() / "Documents/DOS2-Research/native-bridge-research"
LIVE = BASE / "live"
CATALOG = LIVE / "recipes.json"
CATEGORY_LABELS = {
    "Category": "",
}


def _name(row: dict) -> str:
    for key in ("name_zh", "name_en"):
        value = row.get(key)
        if isinstance(value, str) and value:
            return value
    value = row.get("object") or row.get("stats")
    return str(value or "")


def load(path: Path | None = None) -> dict:
    """Index the recipe catalog by material Stats id and by result Stats id."""
    source = Path(path) if path is not None else CATALOG
    document = json.loads(source.read_text(encoding="utf-8"))
    rows = document.get("recipes") if isinstance(document, dict) else document
    by_object: dict[str, list[dict]] = {}
    by_result: dict[str, list[dict]] = {}
    recipes = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        recipe = _describe(row)
        if not recipe["ingredients"] or not recipe["results"]:
            continue
        recipes.append(recipe)
        for ingredient in row.get("objects") or []:
            identifier = ingredient.get("object")
            if isinstance(identifier, str) and identifier:
                by_object.setdefault(identifier, []).append(recipe)
        for result in row.get("results") or []:
            identifier = result.get("stats")
            if isinstance(identifier, str) and identifier:
                by_result.setdefault(identifier, []).append(recipe)
    return {"recipes": recipes, "by_object": by_object, "by_result": by_result,
            "source": str(source)}


def _describe(row: dict) -> dict:
    ingredients = []
    for ingredient in row.get("objects") or []:
        name = _name(ingredient)
        if not name:
            continue
        item = {"name": name, "type": ingredient.get("type") or "Object",
                "id": ingredient.get("object")}
        if item not in ingredients:
            ingredients.append(item)
    results = []
    for result in row.get("results") or []:
        name = _name(result)
        if name:
            results.append({"name": name, "id": result.get("stats"),
                            "amount": result.get("amount")})
    station = row.get("crafting_station_name_zh") or row.get("crafting_station")
    return {
        "name": row.get("name"),
        "category": row.get("recipe_category"),
        "ingredients": ingredients,
        "results": results,
        "station": station if isinstance(station, str) and station else None,
    }


def _formula(recipe: dict, *, result_name: str | None = None) -> str:
    left = " + ".join(ingredient["name"] for ingredient in recipe["ingredients"])
    right = result_name or " / ".join(result["name"] for result in recipe["results"])
    text = f"{left} → {right}"
    if recipe.get("station"):
        text += f"（{recipe['station']}）"
    return text


_CACHE: dict = {}


def load_cached(path: Path | None = None) -> dict:
    """The index, parsed once per process (782 rows, ~1 MB of JSON)."""
    key = str(path or CATALOG)
    held = _CACHE.get(key)
    if held is None:
        held = load(path)
        _CACHE[key] = held
    return held


def for_item(index: dict | None, stats_id: str | None, *,
             limit: int = 2) -> dict | None:
    """Two directions for one item: what it can make, and how it is made.

    Returns None when the item takes part in no recipe, so the page can leave the
    whole block out instead of writing "no recipe".
    """
    if not index or not isinstance(stats_id, str) or not stats_id:
        return None
    material = index["by_object"].get(stats_id) or []
    result = index["by_result"].get(stats_id) or []
    if not material and not result:
        return None
    own_name = None
    made = []
    for recipe in result:
        for entry in recipe["results"]:
            if entry["id"] == stats_id:
                own_name = entry["name"]
                break
        if len(made) < limit and _formula(recipe, result_name=own_name) not in made:
            made.append(_formula(recipe, result_name=own_name))
    uses = []
    for recipe in material:
        text = _formula(recipe)
        if len(uses) < limit and text not in uses:
            uses.append(text)
    return {
        "as_material": uses,
        "as_result": made,
        "material_total": len(material),
        "result_total": len(result),
    }


def main() -> int:
    index = load()
    print(f"recipes {len(index['recipes'])}  materials {len(index['by_object'])}  "
          f"results {len(index['by_result'])}")
    for stats_id in sys.argv[1:]:
        print(stats_id, json.dumps(for_item(index, stats_id), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
