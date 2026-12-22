"""Nyugta-adatok betöltése, keresése és kimutatások a webes felülethez."""

from __future__ import annotations

import json
import os
import threading
import unicodedata
from datetime import datetime
from pathlib import Path

from ..categories import FOOD, NON_FOOD, classify_food
from ..catalog import (
    CATALOG_FILENAME,
    catalog_counts,
    load_catalog,
    save_catalog,
    sync_catalog,
)
from ..receipt import (
    enrich_receipts,
    parse_items,
    receipt_datetime,
    receipt_total,
    store_name,
)
from ..render import build_page, pdf_path_for, receipt_year, render_receipts
from ..warranty import OVERRIDES_FILENAME, build_warranty_rows, load_overrides


def fold(value: object) -> str:
    """Ékezet- és kisbetű-független összehasonlításhoz."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return text.casefold().strip()


def format_amount(value: float, suffix: str = " Ft") -> str:
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0.0
    text = f"{number:,.0f}".replace(",", "\u00a0")
    return f"{text}{suffix}" if suffix else text


HONAPOK = (
    "január",
    "február",
    "március",
    "április",
    "május",
    "június",
    "július",
    "augusztus",
    "szeptember",
    "október",
    "november",
    "december",
)


class ReceiptStore:
    """A JSON nyugták a forrás; mtime alapján cache-el, hogy gyors legyen."""

    def __init__(
        self,
        data_dir: Path,
        output_dir: Path,
        country: str = "HU",
        language: str = "hu",
    ):
        self.data_dir = Path(data_dir)
        self.output_dir = Path(output_dir)
        self.country = country.upper()
        self.language = language.lower()
        self._lock = threading.RLock()
        self._signature: tuple[int, int] | None = None
        self._file_state: dict[str, tuple[int, int]] = {}
        self._receipt_by_file: dict[str, dict] = {}
        self._newest_mtime: float = 0.0
        self._receipts: list[dict] = []
        self._by_id: dict[str, dict] = {}
        self._items: dict[str, list[dict]] = {}
        self._meta: dict[str, tuple[datetime | None, str, float]] = {}
        self._rows_by_receipt: dict[str, list[dict]] = {}
        self._item_index: list[dict] | None = None
        self._receipt_haystacks: dict[str, tuple[str, ...]] = {}
        self._pdf_cache: dict[str, tuple[int, int]] = {}
        self._warranty_signature = None
        self._warranty_rows: list[dict] = []
        self._catalog: dict | None = None
        self._catalog_disk_mtime: float | None = None
        self._catalog_receipt_signature: tuple[int, int] | None = None

    # -- betöltés ------------------------------------------------------
    @property
    def receipts_dir(self) -> Path:
        return self.data_dir / "receipts" / self.country

    def token_exists(self) -> bool:
        return (self.data_dir / f"token_{self.country}.json").is_file()

    @property
    def catalog_path(self) -> Path:
        return self.data_dir / CATALOG_FILENAME

    def _invalidate_derived(self) -> None:
        """A katalógustól függő, gyorsítótárazott sorok/indexek törlése."""
        with self._lock:
            self._item_index = None
            self._rows_by_receipt.clear()
            self._receipt_haystacks.clear()

    def catalog(self) -> dict:
        """A cikkszám-katalógus betöltése és szinkronizálása a nyugtákkal."""
        self.refresh()
        with self._lock:
            disk_mtime = self._catalog_mtime()
            loaded = False
            first_time = False
            if self._catalog is None or disk_mtime != self._catalog_disk_mtime:
                first_time = not self.catalog_path.is_file()
                self._catalog = load_catalog(self.catalog_path)
                self._catalog_disk_mtime = disk_mtime
                self._catalog_receipt_signature = None
                self._invalidate_derived()
                loaded = True
            if self._catalog_receipt_signature == self._signature and not loaded:
                return self._catalog
            new_article_ids: set[str] = set()
            changed = sync_catalog(
                self._catalog,
                self._receipts,
                bootstrap_approved=first_time,
                items_getter=self.items,
                new_article_ids=new_article_ids,
            )
            if changed or first_time:
                save_catalog(self.catalog_path, self._catalog)
                self._catalog_disk_mtime = self._catalog_mtime()
            if changed:
                if new_article_ids:
                    affected = {
                        receipt_id
                        for receipt_id, items in self._items.items()
                        if any(
                            str(item.get("art_id") or "") in new_article_ids
                            for item in items
                        )
                    }
                    for receipt_id in affected:
                        self._rows_by_receipt.pop(receipt_id, None)
                    if affected:
                        self._item_index = None
                self._receipt_haystacks.clear()
            self._catalog_receipt_signature = self._signature
            return self._catalog

    def catalog_pending_count(self) -> int:
        return int(catalog_counts(self.catalog()).get("pending", 0))

    def update_catalog_entry(self, article_id: str, **fields) -> dict | None:
        with self._lock:
            catalog = self.catalog()
            entry = catalog.get("articles", {}).get(str(article_id))
            if not isinstance(entry, dict):
                return None
            entry.update(fields)
            entry["updated_at"] = datetime.now().isoformat(timespec="seconds")
            if entry.get("status") == "approved" and not entry.get("approved_at"):
                entry["approved_at"] = datetime.now().date().isoformat()
            save_catalog(self.catalog_path, catalog)
            self._catalog = catalog
            self._catalog_disk_mtime = self._catalog_mtime()
            self._catalog_receipt_signature = self._signature
            self._invalidate_derived()
            self.invalidate_warranty()
            return entry

    def invalidate_catalog(self) -> None:
        with self._lock:
            self._catalog = None
            self._catalog_disk_mtime = None
            self._catalog_receipt_signature = None
            self._invalidate_derived()
            self.invalidate_warranty()

    def points_snapshot(self) -> dict:
        """A legutóbb elmentett Lidl Pontok pillanatkép (üres dict, ha nincs)."""
        from ..points import SNAPSHOT_FILENAME, load_snapshot

        return load_snapshot(self.data_dir / SNAPSHOT_FILENAME)

    def _signature_now(self) -> tuple[int, int]:
        # A nyugta-JSON-ek only név szerint jönnek-létre/módosulnak (atomikus
        # írás), ezért a könyvtár mtime/ctime-jából olcsón látszik a változás;
        # nem kell minden fájlt külön statolni minden ellenőrzésnél.
        try:
            st = self.receipts_dir.stat()
        except OSError:
            return (0, 0)
        return (st.st_mtime_ns, st.st_ctime_ns)

    def refresh(self, force: bool = False) -> None:
        with self._lock:
            signature = self._signature_now()
            if not force and signature == self._signature:
                return
            entries: dict[str, tuple[Path, int, int]] = {}
            newest = 0.0
            try:
                with os.scandir(self.receipts_dir) as scan:
                    for entry in scan:
                        if not entry.name.endswith(".json"):
                            continue
                        try:
                            if not entry.is_file():
                                continue
                            st = entry.stat()
                        except OSError:
                            continue
                        entries[entry.name] = (
                            Path(entry.path),
                            st.st_mtime_ns,
                            st.st_size,
                        )
                        if st.st_mtime > newest:
                            newest = st.st_mtime
            except OSError:
                pass

            old_by_file = self._receipt_by_file
            new_by_file: dict[str, dict] = {}
            new_state: dict[str, tuple[int, int]] = {}
            stale_ids: set[str] = set()
            for name, (path, mtime_ns, size) in entries.items():
                previous = old_by_file.get(name)
                if (
                    not force
                    and previous is not None
                    and self._file_state.get(name) == (mtime_ns, size)
                ):
                    new_by_file[name] = previous
                    new_state[name] = (mtime_ns, size)
                    continue
                if previous is not None:
                    stale_ids.add(str(previous.get("id") or ""))
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                new_by_file[name] = payload
                new_state[name] = (mtime_ns, size)

            for name, previous in old_by_file.items():
                if name not in new_by_file:
                    stale_ids.add(str(previous.get("id") or ""))

            receipts = list(new_by_file.values())
            receipts.sort(
                key=lambda item: receipt_datetime(item) or datetime.min, reverse=True
            )
            enrich_receipts(receipts)
            new_by_id = {str(item.get("id") or ""): item for item in receipts}
            stale_ids |= set(self._by_id) - set(new_by_id)
            # Ha egy régi nyugta boltneve utólag kiegészült (enrich), a hozzá
            # tartozó sor-cache is frissüljön.
            for receipt_id, meta in self._meta.items():
                receipt = new_by_id.get(receipt_id)
                if receipt is not None and store_name(receipt) != meta[1]:
                    stale_ids.add(receipt_id)
            for receipt_id in stale_ids:
                self._items.pop(receipt_id, None)
                self._rows_by_receipt.pop(receipt_id, None)

            self._receipt_by_file = new_by_file
            self._file_state = new_state
            self._newest_mtime = newest
            self._receipts = receipts
            self._by_id = new_by_id
            self._meta.clear()
            self._receipt_haystacks.clear()
            self._item_index = None
            self._warranty_signature = None
            self._signature = signature

    @property
    def receipts(self) -> list[dict]:
        self.refresh()
        return self._receipts

    def get(self, receipt_id: str) -> dict | None:
        self.refresh()
        return self._by_id.get(str(receipt_id))

    def items(self, receipt: dict) -> list[dict]:
        with self._lock:
            key = str(receipt.get("id") or "")
            if key and key in self._items:
                return self._items[key]
            items = parse_items(receipt)
            if key:
                self._items[key] = items
            return items

    # -- szűrés --------------------------------------------------------
    def _meta_for(self, receipt: dict) -> tuple[datetime | None, str, float]:
        """Egy nyugta dátumának, boltjának és végösszegének cache-elt értéke."""
        key = str(receipt.get("id") or "")
        meta = self._meta.get(key) if key else None
        if meta is None:
            meta = (
                receipt_datetime(receipt),
                store_name(receipt),
                receipt_total(receipt),
            )
            if key:
                self._meta[key] = meta
        return meta

    def _haystack_for(
        self,
        receipt: dict,
        moment: datetime | None,
        receipt_store: str,
        total: float,
        catalog: dict,
    ) -> tuple[str, ...]:
        key = str(receipt.get("id") or "")
        cached = self._receipt_haystacks.get(key) if key else None
        if cached is not None:
            return cached
        values: list[str] = [
            receipt_store,
            key,
            moment.strftime("%Y-%m-%d") if moment else "",
            f"{total:.0f}",
        ]
        for item in self.items(receipt):
            article_id = str(item.get("art_id") or "")
            values.append(str(item.get("name") or ""))
            values.append(article_id)
            entry = catalog.get("articles", {}).get(article_id)
            if isinstance(entry, dict) and entry.get("status") in (
                "approved",
                "pending",
            ):
                values.append(str(entry.get("name") or ""))
        haystack = tuple(fold(value) for value in values)
        if key:
            self._receipt_haystacks[key] = haystack
        return haystack

    def years(self) -> list[int]:
        years = {
            meta[0].year
            for meta in (self._meta_for(item) for item in self.receipts)
            if meta[0]
        }
        return sorted(years, reverse=True)

    def stores(self) -> list[str]:
        return sorted(
            {
                meta[1]
                for meta in (self._meta_for(item) for item in self.receipts)
                if meta[1]
            }
        )

    def search(
        self,
        query: str = "",
        year: int | None = None,
        store: str = "",
        limit: int | None = None,
    ) -> list[dict]:
        needle = fold(query)
        result: list[dict] = []
        catalog = self.catalog() if needle else None
        for receipt in self.receipts:
            moment, receipt_store, total = self._meta_for(receipt)
            if year and (moment is None or moment.year != year):
                continue
            if store and receipt_store != store:
                continue
            if needle:
                haystack = self._haystack_for(
                    receipt, moment, receipt_store, total, catalog
                )
                if not any(needle in value for value in haystack):
                    continue
            result.append(receipt)
            if limit and len(result) >= limit:
                break
        return result

    # -- tételek -------------------------------------------------------
    def _rows_for_receipt(self, receipt: dict, catalog: dict) -> list[dict]:
        moment, store, _total = self._meta_for(receipt)
        receipt_id = str(receipt.get("id") or "")
        articles = catalog.get("articles", {})
        rows: list[dict] = []
        for item in self.items(receipt):
            name = str(item.get("name") or "")
            article_id = str(item.get("art_id") or "")
            amount = float(item.get("line_total") or 0)
            category = classify_food(name, article_id, catalog)
            entry = articles.get(article_id)
            catalog_name = ""
            if isinstance(entry, dict) and entry.get("status") in (
                "approved",
                "pending",
            ):
                catalog_name = str(entry.get("name") or "")
            rows.append(
                {
                    "receipt_id": receipt_id,
                    "date": moment,
                    "store": store,
                    "name": name,
                    "catalog_name": catalog_name,
                    "art_id": article_id,
                    "quantity": float(item.get("quantity") or 0),
                    "unit_price": float(item.get("unit_price") or 0),
                    "line_total": amount,
                    "category": category,
                    "food_amount": amount if category == FOOD else 0.0,
                    "non_food_amount": (
                        amount if category == NON_FOOD else 0.0
                    ),
                    "tax": str(item.get("tax") or ""),
                    "_search": (
                        fold(name),
                        fold(article_id),
                        fold(catalog_name),
                    ),
                }
            )
        return rows

    def item_rows(self) -> list[dict]:
        """Az összes nyugtatétel egy lapos, kereshető listában."""
        self.refresh()
        catalog = self.catalog()
        with self._lock:
            if self._item_index is not None:
                return self._item_index
            rows: list[dict] = []
            valid_ids: set[str] = set()
            for receipt in self._receipts:
                receipt_id = str(receipt.get("id") or "")
                if receipt_id:
                    valid_ids.add(receipt_id)
                cached = (
                    self._rows_by_receipt.get(receipt_id) if receipt_id else None
                )
                if cached is None:
                    cached = self._rows_for_receipt(receipt, catalog)
                    if receipt_id:
                        self._rows_by_receipt[receipt_id] = cached
                rows.extend(cached)
            for stale in list(self._rows_by_receipt):
                if stale not in valid_ids:
                    self._rows_by_receipt.pop(stale, None)
            rows.sort(
                key=lambda row: (row["date"] or datetime.min, row["name"]),
                reverse=True,
            )
            self._item_index = rows
            return rows

    def search_items(self, query: str = "") -> list[dict]:
        """Részleges, ékezetfüggetlen keresés a tételek között."""
        needle = fold(query)
        rows = self.item_rows()
        if not needle:
            return rows
        return [
            row
            for row in rows
            if any(needle in value for value in row["_search"])
        ]

    @staticmethod
    def _period(moment: datetime | None, group: str) -> tuple[str, str]:
        """Időszak-kulcs és felirat az éves/havi bontáshoz."""
        if moment is None:
            return "ismeretlen", "Ismeretlen dátum"
        if group == "month":
            return (
                f"{moment.year}-{moment.month:02d}",
                f"{moment.year}. {HONAPOK[moment.month - 1]}",
            )
        return str(moment.year), str(moment.year)

    def item_summary(self, rows: list[dict], group: str = "year") -> dict:
        """A találatok összesítője, opcionális éves/havi bontással."""
        food_total = sum(float(row["food_amount"] or 0) for row in rows)
        non_food_total = sum(float(row["non_food_amount"] or 0) for row in rows)
        total = food_total + non_food_total
        receipt_ids = {row["receipt_id"] for row in rows if row["receipt_id"]}
        summary = {
            "total": total,
            "food": food_total,
            "non_food": non_food_total,
            "lines": len(rows),
            "receipts": len(receipt_ids),
            "average": total / len(receipt_ids) if receipt_ids else 0.0,
            "buckets": [],
        }
        if group not in ("year", "month"):
            return summary

        buckets: dict[str, dict] = {}
        for row in rows:
            period, label = self._period(row["date"], group)
            bucket = buckets.setdefault(
                period,
                {
                    "period": period,
                    "label": label,
                    "amount": 0.0,
                    "food": 0.0,
                    "non_food": 0.0,
                    "lines": 0,
                    "receipts": set(),
                },
            )
            bucket["amount"] += float(row["line_total"] or 0)
            bucket["food"] += float(row["food_amount"] or 0)
            bucket["non_food"] += float(row["non_food_amount"] or 0)
            bucket["lines"] += 1
            if row["receipt_id"]:
                bucket["receipts"].add(row["receipt_id"])

        for bucket in buckets.values():
            bucket["receipts"] = len(bucket["receipts"])
        summary["buckets"] = sorted(
            buckets.values(),
            key=lambda bucket: (
                bucket["period"] == "ismeretlen",
                bucket["period"],
            ),
            reverse=True,
        )
        return summary

    def period_report(self, group: str = "year") -> dict:
        """Nyugta-szintű időszak-kimutatás a Food / Non Food bontással.

        A végösszegek a nyugták összegéből jönnek (a tétel nélküli, pl.
        BROKEN_HTML nyugták is számítanak), a Food / Non Food oszlopokat
        pedig a tételek arányában osztjuk el, hogy a két oszlop összege
        pontosan az Összeg legyen. Ezt használja az áttekintő és a Tételek
        oldal éves/havi bontása is, így a két nézet ugyanazt mutatja.
        """
        keyed = group in ("year", "month")
        buckets: dict[str, dict] = {}

        def bucket_for(moment: datetime | None) -> dict:
            if keyed:
                period, label = self._period(moment, group)
            else:
                period, label = "osszes", "Összesen"
            return buckets.setdefault(
                period,
                {
                    "period": period,
                    "label": label,
                    "amount": 0.0,
                    "food": 0.0,
                    "non_food": 0.0,
                    "food_raw": 0.0,
                    "non_food_raw": 0.0,
                    "lines": 0,
                    "receipts": 0,
                },
            )

        for receipt in self.receipts:
            moment, _store, total = self._meta_for(receipt)
            if keyed and moment is None:
                continue
            bucket = bucket_for(moment)
            bucket["receipts"] += 1
            bucket["amount"] += total

        for row in self.item_rows():
            moment = row["date"]
            if keyed and moment is None:
                continue
            bucket = bucket_for(moment)
            amount = float(row["line_total"] or 0)
            bucket["lines"] += 1
            if row["category"] == NON_FOOD:
                bucket["non_food_raw"] += amount
            else:
                bucket["food_raw"] += amount

        # A Food / Non Food bontást a tételek arányában osztjuk el a nyugta
        # végösszegére, így a két oszlop összege pontosan az Összeg.
        for bucket in buckets.values():
            total_int = round(bucket["amount"])
            food_weight = max(bucket["food_raw"], 0.0)
            non_food_weight = max(bucket["non_food_raw"], 0.0)
            weight_total = food_weight + non_food_weight
            if weight_total > 0:
                food_int = round(total_int * food_weight / weight_total)
                food_int = max(0, min(total_int, food_int))
            else:
                food_int = total_int
            bucket["food"] = food_int
            bucket["non_food"] = total_int - food_int

        ordered = sorted(
            buckets.values(),
            key=lambda bucket: (
                bucket["period"] in ("ismeretlen", "osszes"),
                bucket["period"],
            ),
            reverse=True,
        )
        total = sum(bucket["amount"] for bucket in ordered)
        receipts_count = sum(bucket["receipts"] for bucket in ordered)
        return {
            "total": total,
            "food": sum(bucket["food"] for bucket in ordered),
            "non_food": sum(bucket["non_food"] for bucket in ordered),
            "lines": sum(bucket["lines"] for bucket in ordered),
            "receipts": receipts_count,
            "average": total / receipts_count if receipts_count else 0.0,
            "buckets": ordered,
        }

    # -- statisztika ---------------------------------------------------
    def _pdf_count(self) -> int:
        """PDF-ek száma évenkénti bontásban, könyvtár-mtime szerinti cache-sel."""
        with self._lock:
            if not self.output_dir.is_dir():
                self._pdf_cache.clear()
                return 0
            total = 0
            seen: set[str] = set()
            try:
                entries = list(os.scandir(self.output_dir))
            except OSError:
                return 0
            for entry in entries:
                try:
                    if not entry.is_dir():
                        continue
                    # Windows-on a scandir DirEntry.stat() az APA könyvtár
                    # enumerálásából származó, elavult mtime-ot adhat; a
                    # friss értékhez közvetlen stat kell.
                    mtime_ns = os.stat(entry.path).st_mtime_ns
                    cached = self._pdf_cache.get(entry.name)
                    if cached is not None and cached[0] == mtime_ns:
                        count = cached[1]
                    else:
                        count = 0
                        with os.scandir(entry.path) as files:
                            for file_entry in files:
                                if file_entry.name.endswith(".pdf") and file_entry.is_file():
                                    count += 1
                        self._pdf_cache[entry.name] = (mtime_ns, count)
                    seen.add(entry.name)
                    total += count
                except OSError:
                    continue
            for stale in set(self._pdf_cache) - seen:
                self._pdf_cache.pop(stale, None)
            return total

    def stats(self, food_split: bool = True) -> dict:
        receipts = self.receipts
        metas = [self._meta_for(item) for item in receipts]
        dated = [meta[0] for meta in metas if meta[0]]
        yearly: list[dict] = []
        if food_split:
            for bucket in self.period_report("year")["buckets"]:
                if bucket["period"] == "ismeretlen":
                    continue
                yearly.append(
                    {
                        "year": int(bucket["period"]),
                        "count": bucket["receipts"],
                        "total": bucket["amount"],
                        "food": bucket["food"],
                        "non_food": bucket["non_food"],
                    }
                )
        else:
            # A healthcheck ne építse fel a tételindexet.
            totals: dict[int, dict] = {}
            for moment, _store, total in metas:
                if not moment:
                    continue
                bucket = totals.setdefault(
                    moment.year,
                    {"year": moment.year, "count": 0, "total": 0.0, "food": 0, "non_food": 0},
                )
                bucket["count"] += 1
                bucket["total"] += total
            yearly = sorted(totals.values(), key=lambda row: row["year"], reverse=True)

        return {
            "token": self.token_exists(),
            "receipts": len(receipts),
            "date_from": min(dated).strftime("%Y-%m-%d") if dated else "",
            "date_to": max(dated).strftime("%Y-%m-%d") if dated else "",
            "total": round(sum(meta[2] for meta in metas), 2),
            "pdfs": self._pdf_count(),
            "last_fetch": self._newest_mtime,
            "yearly": yearly,
        }

    def new_receipts_since(self, timestamp: float) -> tuple[int, float]:
        """Az adott időpont után letöltött nyugták száma és összege."""
        count = 0
        total = 0.0
        for path in self.receipts_dir.glob("*.json"):
            try:
                if path.stat().st_mtime < timestamp:
                    continue
                receipt = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            count += 1
            total += receipt_total(receipt)
        return count, total

    # -- kimutatások ---------------------------------------------------
    @property
    def warranty_overrides_path(self) -> Path:
        return self.data_dir / OVERRIDES_FILENAME

    def _warranty_overrides_mtime(self) -> float:
        try:
            return self.warranty_overrides_path.stat().st_mtime
        except OSError:
            return 0.0

    def _catalog_mtime(self) -> float:
        try:
            return self.catalog_path.stat().st_mtime
        except OSError:
            return 0.0

    def warranty_rows(self) -> list[dict]:
        self.refresh()
        catalog = self.catalog()
        with self._lock:
            signature = (
                self._signature,
                self._warranty_overrides_mtime(),
                self._catalog_mtime(),
            )
            if self._warranty_signature == signature:
                return self._warranty_rows
            overrides = load_overrides(self.warranty_overrides_path)
            rows = build_warranty_rows(
                self.receipts,
                self.output_dir,
                overrides=overrides,
                catalog=catalog,
                items_getter=self.items,
            )
            self._warranty_rows = rows
            self._warranty_signature = signature
            return rows

    def invalidate_warranty(self) -> None:
        with self._lock:
            self._warranty_signature = None
            self._warranty_rows = []

    # -- fájlok --------------------------------------------------------
    def pdf_path(self, receipt: dict) -> Path:
        return pdf_path_for(receipt, self.output_dir)

    def jpg_path(self, receipt: dict) -> Path:
        return self.pdf_path(receipt).with_suffix(".jpg")

    def ensure_jpg(self, receipt: dict, quality: int = 90) -> Path:
        """Visszaadja a JPG útvonalát; ha nincs, menet közben legyártja."""
        path = self.jpg_path(receipt)
        if path.is_file():
            return path
        render_receipts(
            [receipt],
            self.output_dir,
            formats=("jpg",),
            force=True,
            logo_cache_dir=self.data_dir,
            quality=quality,
            progress=lambda _message: None,
        )
        return path

    def preview_html(self, receipt: dict) -> str:
        return build_page(
            receipt, logo_cache_dir=None, paper_copy=True, preview=True
        )

    def report_paths(self) -> dict[str, Path]:
        country = self.country
        output = self.output_dir
        return {
            "index_xlsx": output / f"nyugtak_index_{country}.xlsx",
            "index_csv": output / f"nyugtak_index_{country}.csv",
            "items_csv": output / f"nyugtak_tetelek_{country}.csv",
            "warranty_xlsx": output / f"muszaki_garancia_{country}.xlsx",
        }

    @staticmethod
    def receipt_year(receipt: dict) -> str:
        return receipt_year(receipt)
