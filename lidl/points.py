"""Lidl Pontok: egyenleg az API-ból és statisztika a letöltött nyugtákból.

A Lidl 2026 júliusában vezette be a Lidl Pontokat Magyarországon. A nyugta
részletes JSON-je minden vásárlásnál tartalmazza a jóváírt pontot
(``collectingModel``), az egyenleg pedig a kezdőképernyő ``collectingModel``
moduljából kérhető le (``LidlClient.points``).

Fontos: a ``pointsDate`` jelentése eltérő attól függően, hogy a pont már
jóváírható-e:

- ``arePointsAvailable: true``  → a pont **lejárati** ideje (kb. 24 hónap),
- ``arePointsAvailable: false`` → a pont **jóváírásának** napja (1 nap).
"""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable

from .receipt import receipt_datetime

MODULE_NAME = "collectingModel"
MODULE_VERSION = 1


def points_model(receipt: dict) -> dict:
    """A nyugta pont-modellje (üres dict, ha nincs)."""
    model = receipt.get("collectingModel")
    return model if isinstance(model, dict) else {}


def earned_stats(receipts: Iterable[dict]) -> dict:
    """A nyugtákból számolt pont-statisztika (hálózat és token nélkül)."""
    total = available = pending = 0
    count = 0
    monthly: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    expiring: dict[str, int] = defaultdict(int)
    pending_dates: dict[str, int] = defaultdict(int)
    dated: list[tuple[object, int]] = []

    for receipt in receipts:
        model = points_model(receipt)
        if not model:
            continue
        points = int(model.get("points") or 0)
        count += 1
        total += points
        moment = receipt_datetime(receipt)
        if moment is not None:
            dated.append((moment, points))
            bucket = monthly[f"{moment:%Y-%m}"]
            bucket[0] += points
            bucket[1] += 1

        stamp = str(model.get("pointsDate") or "")[:7]
        if not stamp:
            continue
        if model.get("arePointsAvailable"):
            available += points
            expiring[stamp] += points
        else:
            pending += points
            pending_dates[str(model.get("pointsDate"))[:10]] += points

    dated.sort(key=lambda item: item[0])
    return {
        "total": total,
        "available": available,
        "pending": pending,
        "receipts": count,
        "first": f"{dated[0][0]:%Y-%m-%d}" if dated else None,
        "last": f"{dated[-1][0]:%Y-%m-%d}" if dated else None,
        "monthly": [
            {"month": month, "points": values[0], "receipts": values[1]}
            for month, values in sorted(monthly.items())
        ],
        "expiring": [
            {"month": month, "points": points}
            for month, points in sorted(expiring.items())
        ],
        "pending_dates": [
            {"date": day, "points": points}
            for day, points in sorted(pending_dates.items())
        ],
    }


def latest_store_code(receipts: Iterable[dict]) -> str | None:
    """A legutóbbi nyugta bolt-kódja (a pont-modulhoz storeId kell)."""
    best: tuple[object, str] | None = None
    for receipt in receipts:
        store = receipt.get("store") or {}
        code = str(store.get("id") or store.get("code") or "").strip()
        moment = receipt_datetime(receipt)
        if not code or moment is None:
            continue
        if best is None or moment > best[0]:
            best = (moment, code)
    return best[1] if best else None


def reward_rows(model: dict) -> list[dict]:
    """A pont-modul jutalom-katalógusa, pont szerint növekvő sorrendben."""
    rows: list[dict] = []
    for item in model.get("rewards") or []:
        points = int(item.get("points") or 0)
        if not points:
            continue
        rows.append(
            {
                "points": points,
                "title": str(item.get("summary") or "").strip(),
                "discount": str(item.get("discountTitle") or "").strip(),
                "status": str(item.get("status") or "").strip(),
                "id": str(item.get("id") or ""),
            }
        )
    rows.sort(key=lambda row: row["points"])
    return rows
