"""Bevásárlólista – egyszerű, fájlalapú tárhely.

A lista a ``data/shopping_list.json`` fájlban él, a többi helyi adathoz
hasonlóan. Egy felhasználós, kis adatmennyiségű használatra készült; a
műveletek atomikusan írják a teljes fájlt.
"""

from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path

SHOPPING_FILENAME = "shopping_list.json"
SHOPPING_VERSION = 1


class ShoppingList:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._items: list[dict] | None = None

    # -- betöltés / mentés --------------------------------------------
    def _load(self) -> None:
        items: list[dict] = []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict):
            raw_items = raw.get("items")
        elif isinstance(raw, list):
            raw_items = raw
        else:
            raw_items = []
        for item in raw_items or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            note = str(item.get("note") or "").strip()
            # Régi formátum: a mennyiség külön mező volt. Egyszeri átvétel
            # a megjegyzésbe, hogy semmi ne vesszen el.
            quantity = str(item.get("quantity") or "").strip()
            if quantity:
                note = f"{quantity} · {note}" if note else quantity
            items.append(
                {
                    "id": str(item.get("id") or uuid.uuid4().hex),
                    "name": name[:120],
                    "note": note[:200],
                    "done": bool(item.get("done")),
                }
            )
        self._items = items

    def _ensure(self) -> None:
        if self._items is None:
            self._load()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": SHOPPING_VERSION,
            "items": self._items or [],
        }
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(self.path)

    # -- olvasás -------------------------------------------------------
    def items(self) -> list[dict]:
        with self._lock:
            self._ensure()
            return [dict(item) for item in self._items or []]

    def active(self) -> list[dict]:
        with self._lock:
            self._ensure()
            return [dict(item) for item in self._items or [] if not item["done"]]

    def done(self) -> list[dict]:
        with self._lock:
            self._ensure()
            return [dict(item) for item in self._items or [] if item["done"]]

    def count_active(self) -> int:
        with self._lock:
            self._ensure()
            return sum(1 for item in self._items or [] if not item["done"])

    def count_done(self) -> int:
        with self._lock:
            self._ensure()
            return sum(1 for item in self._items or [] if item["done"])

    # -- módosítás -----------------------------------------------------
    def add(self, name: str, note: str = "") -> dict:
        name = str(name or "").strip()[:120]
        if not name:
            raise ValueError("A termék neve kötelező.")
        note = str(note or "").strip()[:200]
        with self._lock:
            self._ensure()
            if any(
                not item["done"] and item["name"].casefold() == name.casefold()
                for item in self._items or []
            ):
                raise ValueError("Ez a tétel már szerepel a listán.")
            item = {
                "id": uuid.uuid4().hex,
                "name": name,
                "note": note,
                "done": False,
            }
            self._items = [*(self._items or []), item]
            self._save()
            return dict(item)

    def update(self, item_id: str, name: str, note: str = "") -> dict | None:
        name = str(name or "").strip()[:120]
        if not name:
            raise ValueError("A termék neve kötelező.")
        note = str(note or "").strip()[:200]
        with self._lock:
            self._ensure()
            target = next(
                (
                    item
                    for item in self._items or []
                    if item["id"] == str(item_id)
                ),
                None,
            )
            if target is None:
                return None
            if not target["done"] and any(
                other["id"] != target["id"]
                and not other["done"]
                and other["name"].casefold() == name.casefold()
                for other in self._items or []
            ):
                raise ValueError("Ez a tétel már szerepel a listán.")
            target["name"] = name
            target["note"] = note
            self._save()
            return dict(target)

    def toggle(self, item_id: str) -> bool | None:
        with self._lock:
            self._ensure()
            for item in self._items or []:
                if item["id"] != str(item_id):
                    continue
                item["done"] = not item["done"]
                self._save()
                return item["done"]
        return None

    def delete(self, item_id: str) -> bool:
        with self._lock:
            self._ensure()
            before = len(self._items or [])
            self._items = [
                item for item in self._items or [] if item["id"] != str(item_id)
            ]
            if len(self._items) == before:
                return False
            self._save()
            return True

    def clear_done(self) -> int:
        with self._lock:
            self._ensure()
            before = len(self._items or [])
            self._items = [item for item in self._items or [] if not item["done"]]
            removed = before - len(self._items)
            if removed:
                self._save()
            return removed
