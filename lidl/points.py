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

import json
import os
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .receipt import receipt_datetime

MODULE_NAME = "collectingModel"
MODULE_VERSION = 1
SNAPSHOT_FILENAME = "points.json"


def points_model(receipt: dict) -> dict:
    """A nyugta pont-modellje (üres dict, ha nincs)."""
    model = receipt.get("collectingModel")
    return model if isinstance(model, dict) else {}


def _parse_points_stamp(value: object) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def pending_credit_due(model: dict, now: datetime | None = None) -> bool:
    """Igaz, ha a nyugta még függőként van jelölve, de a jóváírás napja már eljött.

    A vásárlás napján letöltött nyugta JSON ``arePointsAvailable: false``
    értéket és a másnapi jóváírás dátumát tartalmazza; ezt a Lidl később már
    jóváírtként (a valódi lejárati dátummal) adja vissza, ezért az ilyen
    nyugtákat újra le kell kérni.
    """
    if not isinstance(model, dict) or model.get("arePointsAvailable"):
        return False
    try:
        points = int(model.get("points") or 0)
    except (TypeError, ValueError):
        points = 0
    if points <= 0:
        return False
    credit_at = _parse_points_stamp(model.get("pointsDate"))
    if credit_at is None:
        return False
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return credit_at <= now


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


def _plus_24_months(day: str) -> str:
    """Becsült lejárat a még függőben lévő ponthoz (vásárlás + 24 hónap - 1 nap)."""
    import calendar
    from datetime import date, timedelta

    try:
        year, month, daynum = (int(part) for part in day[:10].split("-"))
    except (TypeError, ValueError):
        return ""
    year += 2
    daynum = min(daynum, calendar.monthrange(year, month)[1])
    return (date(year, month, daynum) - timedelta(days=1)).isoformat()


def expiry_batches(receipts: Iterable[dict]) -> list[dict]:
    """Pont-kötegek lejárati sorrendben (a legkorábban lejáró elöl).

    A jóváírt pontnál a ``pointsDate`` a lejárat; a még függőnél a vásárlás
    napja + 24 hónap a becslés (a jóváírás után az API adja a pontos dátumot).
    """
    batches: list[dict] = []
    for receipt in receipts:
        model = points_model(receipt)
        points = int(model.get("points") or 0)
        if not model or points <= 0:
            continue
        stamp = str(model.get("pointsDate") or "")[:10]
        moment = receipt_datetime(receipt)
        if model.get("arePointsAvailable") and stamp:
            expiry, estimated = stamp, False
        else:
            expiry, estimated = _plus_24_months(f"{moment:%Y-%m-%d}" if moment else ""), True
        if not expiry:
            continue
        batches.append(
            {
                "date": f"{moment:%Y-%m-%d}" if moment else None,
                "expiry": expiry,
                "points": points,
                "estimated": estimated,
            }
        )
    batches.sort(key=lambda item: (item["expiry"], item["date"] or ""))
    return batches


def remaining_expiries(batches: list[dict], balance: int) -> dict:
    """A mostani egyenleg lejárati bontása, FIFO szerint.

    A Lidl a mindenkori egyenlegből mindig a **korábban szerzett** pontokat
    használja fel először, ezért a megmaradt pont a legutóbb szerzett kötegek.
    A számítás a legrégebbi kötegektől vonja le a hiányzó pontot.
    """
    total = sum(int(item["points"]) for item in batches)
    drop = max(0, total - max(0, int(balance)))
    remaining: list[dict] = []
    for item in batches:
        points = int(item["points"])
        if drop >= points:
            drop -= points
            continue
        remaining.append({**item, "points": points - drop})
        drop = 0
    grouped: dict[str, dict] = {}
    for item in remaining:
        month = item["expiry"][:7]
        row = grouped.setdefault(
            month, {"month": month, "points": 0, "expiry": item["expiry"], "estimated": False}
        )
        row["points"] += item["points"]
        row["expiry"] = min(row["expiry"], item["expiry"])
        row["estimated"] = row["estimated"] or bool(item["estimated"])
    return {
        "total_earned": total,
        "balance": int(balance),
        "dropped": max(0, total - int(balance)),
        "surplus": max(0, int(balance) - total),
        "remaining": sum(item["points"] for item in remaining),
        "months": [grouped[key] for key in sorted(grouped)],
    }


def load_points_receipts(receipts_dir: Path) -> list[dict]:
    """Csak a pont-számításhoz kellő mezők (gyors, nem bővíti a nyugtákat)."""
    rows: list[dict] = []
    for path in sorted(Path(receipts_dir).glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        model = data.get("collectingModel")
        if not isinstance(model, dict):
            continue
        rows.append(
            {
                "date": data.get("date"),
                "store": data.get("store") or {},
                "collectingModel": model,
            }
        )
    return rows


def build_snapshot(model: dict, receipts: Iterable[dict], moment: datetime | None = None) -> dict:
    """A felületnek elmentett pillanatkép (egy adag API-hívásból)."""
    balance = int(model.get("availablePoints") or 0)
    stats = earned_stats(receipts)
    plan = remaining_expiries(expiry_batches(receipts), balance)
    return {
        "updated_at": (moment or datetime.now()).strftime("%Y-%m-%d %H:%M:%S"),
        "balance": balance,
        "store_id": str(model.get("storeId") or ""),
        "rewards": reward_rows(model),
        "earned": stats,
        "expiry": plan,
    }


def save_snapshot(path: Path, snapshot: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(snapshot, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def load_snapshot(path: Path) -> dict:
    """A mentett pillanatkép; üres dict, ha még nincs vagy hibás."""
    path = Path(path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
