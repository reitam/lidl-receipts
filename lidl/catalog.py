"""Cikkszám-alapú termékkatalógus a garancia- és Food/Non Food besoroláshoz.

A nyugtákon a terméknevek rövidítettek, a cikkszám viszont stabil. Ebben a
katalógusban cikkszám szerint tároljuk a kanonikus nevet, a Food/Non Food
kategóriát, a műszaki/garanciás jelölést és a garancia éveit.

Az új cikkszámok `pending` állapotba kerülnek: a szabályok csak javaslatot
adnak, a véglegesítés felhasználói jóváhagyással történik.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

from .categories import FOOD, NON_FOOD, classify_food
from .receipt import clean_item_name, parse_items, receipt_datetime
from .warranty import classify_item

CATALOG_FILENAME = "article_catalog.json"
CATALOG_VERSION = 1
STATUSES = ("pending", "approved", "rejected")

# Zárt kategórialista: a szabályok és a kézi jóváhagyás is ezt használja.
CATEGORY_OPTIONS = (
    "",
    "Szerszám",
    "Kéziszerszám",
    "Kerti",
    "Kerti gép",
    "Elektromos",
    "Háztartási gép",
    "Mérőműszer",
    "Akkumulátor",
    "Autó",
    "Ruházat",
    "Egyéb",
)


def category_options(extra: list[str] | tuple[str, ...] | None = None) -> tuple[str, ...]:
    """Alap kategóriák + a Beállításokban felvett egyedi kategóriák."""
    values = [value for value in CATEGORY_OPTIONS]
    for item in extra or []:
        value = str(item or "").strip()
        if value and value not in values:
            values.append(value)
    return tuple(values)


def valid_category(value: str, options: tuple[str, ...] | None = None) -> str:
    return value if value in (options or CATEGORY_OPTIONS) else ""


def empty_catalog() -> dict:
    return {"version": CATALOG_VERSION, "articles": {}}


def load_catalog(path: Path) -> dict:
    """A katalógus betöltése; hiányzó vagy hibás fájl esetén üres."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty_catalog()
    if not isinstance(raw, dict):
        return empty_catalog()
    articles = raw.get("articles")
    if not isinstance(articles, dict):
        raw["articles"] = {}
    raw.setdefault("version", CATALOG_VERSION)
    return raw


def save_catalog(path: Path, catalog: dict) -> Path:
    """A katalógus atomikus mentése."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": CATALOG_VERSION,
        "updated": catalog.get("updated", ""),
        "articles": catalog.get("articles", {}),
    }
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)
    return path


def _suggestion_payload(
    name: str,
    food: str,
    technical: bool,
    warranty_years: int,
    category: str,
    confidence: str,
) -> dict:
    return {
        "name": name,
        "food": food,
        "technical": technical,
        "warranty_years": warranty_years,
        "category": category,
        "confidence": confidence,
    }


def suggest_entry(article_id: str, raw_name: str, seen: str = "") -> dict:
    """Új cikkszám javaslata a jelenlegi szabályok alapján."""
    clean = clean_item_name(raw_name, article_id)
    classified = classify_item(clean) or classify_item(raw_name)
    food = classify_food(clean)
    technical = classified is not None

    if classified is not None:
        interpretation, confidence, category = classified
        suggested_name = interpretation
        warranty_years = 3
    else:
        suggested_name = clean
        confidence = "Bizonytalan"
        category = ""
        warranty_years = 0

    category = valid_category(category)
    name = suggested_name or clean or raw_name
    suggestion = _suggestion_payload(
        name, food, technical, warranty_years, category, confidence
    )
    return {
        "name": name,
        "aliases": [raw_name] if raw_name else [],
        "food": food,
        "technical": technical,
        "warranty_years": warranty_years,
        "category": category,
        "confidence": confidence,
        "status": "pending",
        "source": "rule" if classified else "name",
        "suggested": suggestion,
        "first_seen": seen,
        "last_seen": seen,
        "approved_at": "",
    }


def _skip_item(name: str, line_total: float) -> bool:
    if line_total <= 0:
        return True
    lower = name.casefold()
    if lower.startswith(("kedvezmény", "visszav.díj", "visszaváltási", "visszavaltasi")):
        return True
    if "kupon" in lower:
        return True
    return False


def sync_catalog(
    catalog: dict,
    receipts: list[dict],
    *,
    bootstrap_approved: bool = False,
    today: date | None = None,
    items_getter=None,
    new_article_ids: set[str] | None = None,
) -> bool:
    """A nyugtákból hiányzó cikkszámok felvétele.

    ``bootstrap_approved=True`` esetén a meglévő archívum cikkszámait
    kiinduló, jóváhagyott állapotban vesszük fel. Új cikkszámok mindig
    ``pending`` állapotba kerülnek. Az ``items_getter`` opcionálisan cache-elt
    tétellistát adhat nyugtánként; a ``new_article_ids`` gyűjtőbe kerülnek az
    újonnan felvett cikkszámok.
    """
    articles = catalog.setdefault("articles", {})
    changed = False
    today = today or date.today()
    for receipt in receipts:
        moment = receipt_datetime(receipt)
        seen = moment.strftime("%Y-%m-%d") if moment else ""
        items = items_getter(receipt) if items_getter else parse_items(receipt)
        for item in items:
            article_id = str(item.get("art_id") or "").strip()
            raw_name = str(item.get("name") or "").strip()
            if not article_id or not raw_name:
                continue
            if _skip_item(raw_name, float(item.get("line_total") or 0)):
                continue

            entry = articles.get(article_id)
            if entry is None:
                entry = suggest_entry(article_id, raw_name, seen)
                if bootstrap_approved:
                    entry["status"] = "approved"
                    entry["source"] = "bootstrap"
                    entry["approved_at"] = today.isoformat()
                articles[article_id] = entry
                if new_article_ids is not None:
                    new_article_ids.add(article_id)
                changed = True
                continue

            aliases = entry.setdefault("aliases", [])
            if raw_name not in aliases:
                aliases.append(raw_name)
                changed = True
            if seen:
                if not entry.get("first_seen"):
                    entry["first_seen"] = seen
                    changed = True
                if seen > str(entry.get("last_seen") or ""):
                    entry["last_seen"] = seen
                    changed = True

    if changed:
        catalog["version"] = CATALOG_VERSION
        catalog["updated"] = datetime.now().isoformat(timespec="seconds")
    return changed


def entry_for(catalog: dict | None, article_id: str, *, allow_pending: bool = True):
    """A cikkszámhoz tartozó, használható katalógusbejegyzés."""
    if not catalog:
        return None
    entry = catalog.get("articles", {}).get(str(article_id or ""))
    if not isinstance(entry, dict):
        return None
    status = entry.get("status")
    if status == "approved" or (allow_pending and status == "pending"):
        return entry
    return None


def catalog_counts(catalog: dict) -> dict[str, int]:
    counts = {status: 0 for status in STATUSES}
    for entry in catalog.get("articles", {}).values():
        status = str(entry.get("status") or "pending")
        counts[status] = counts.get(status, 0) + 1
    counts["all"] = sum(counts.values())
    return counts


def matching_rows(catalog: dict, status: str, query: str = "") -> list[dict]:
    """A felülethez szűrt, cikkszám szerinti sorok."""
    needle = str(query or "").casefold().strip()
    rows = []
    for article_id, entry in catalog.get("articles", {}).items():
        entry_status = str(entry.get("status") or "pending")
        if status not in ("all", *STATUSES) or (
            status != "all" and entry_status != status
        ):
            continue
        haystack = " ".join(
            [
                article_id,
                str(entry.get("name") or ""),
                " ".join(str(alias) for alias in entry.get("aliases", [])),
                str(entry.get("category") or ""),
            ]
        ).casefold()
        if needle and needle not in haystack:
            continue
        rows.append({"article_id": article_id, **entry})
    rows.sort(
        key=lambda row: (
            row.get("last_seen") or "",
            row.get("name") or "",
            row.get("article_id") or "",
        ),
        reverse=True,
    )
    return rows


def valid_food(value: str) -> str:
    return value if value in (FOOD, NON_FOOD) else FOOD
