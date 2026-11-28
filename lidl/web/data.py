"""Nyugta-adatok betöltése, keresése és kimutatások a webes felülethez."""

from __future__ import annotations

import json
import threading
import unicodedata
from datetime import datetime
from pathlib import Path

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
        self._signature: tuple[int, float] | None = None
        self._receipts: list[dict] = []
        self._by_id: dict[str, dict] = {}
        self._items: dict[str, list[dict]] = {}
        self._warranty_signature = None
        self._warranty_rows: list[dict] = []

    # -- betöltés ------------------------------------------------------
    @property
    def receipts_dir(self) -> Path:
        return self.data_dir / "receipts" / self.country

    def token_exists(self) -> bool:
        return (self.data_dir / f"token_{self.country}.json").is_file()

    def _signature_now(self) -> tuple[int, float]:
        files = list(self.receipts_dir.glob("*.json"))
        newest = max((path.stat().st_mtime for path in files), default=0.0)
        return len(files), newest

    def refresh(self, force: bool = False) -> None:
        with self._lock:
            signature = self._signature_now()
            if not force and signature == self._signature:
                return
            receipts: list[dict] = []
            for path in sorted(self.receipts_dir.glob("*.json")):
                try:
                    receipts.append(json.loads(path.read_text(encoding="utf-8")))
                except (OSError, ValueError):
                    continue
            receipts.sort(
                key=lambda item: receipt_datetime(item) or datetime.min, reverse=True
            )
            enrich_receipts(receipts)
            self._receipts = receipts
            self._by_id = {str(item.get("id") or ""): item for item in receipts}
            self._items.clear()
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
    def years(self) -> list[int]:
        return sorted({receipt_datetime(item).year for item in self.receipts if receipt_datetime(item)}, reverse=True)

    def stores(self) -> list[str]:
        return sorted({store_name(item) for item in self.receipts if store_name(item)})

    def search(
        self,
        query: str = "",
        year: int | None = None,
        store: str = "",
        limit: int | None = None,
    ) -> list[dict]:
        needle = fold(query)
        result: list[dict] = []
        for receipt in self.receipts:
            moment = receipt_datetime(receipt)
            if year and (moment is None or moment.year != year):
                continue
            if store and store_name(receipt) != store:
                continue
            if needle:
                haystack = [
                    store_name(receipt),
                    str(receipt.get("id") or ""),
                    moment.strftime("%Y-%m-%d") if moment else "",
                    f"{receipt_total(receipt):.0f}",
                ]
                for item in self.items(receipt):
                    haystack.append(str(item.get("name") or ""))
                    haystack.append(str(item.get("art_id") or ""))
                if not any(needle in fold(value) for value in haystack):
                    continue
            result.append(receipt)
            if limit and len(result) >= limit:
                break
        return result

    # -- statisztika ---------------------------------------------------
    def stats(self) -> dict:
        receipts = self.receipts
        dated = [receipt_datetime(item) for item in receipts if receipt_datetime(item)]
        yearly: dict[int, dict] = {}
        for receipt in receipts:
            moment = receipt_datetime(receipt)
            if not moment:
                continue
            bucket = yearly.setdefault(moment.year, {"year": moment.year, "count": 0, "total": 0.0})
            bucket["count"] += 1
            bucket["total"] += receipt_total(receipt)
        files = list(self.receipts_dir.glob("*.json"))
        pdfs = list(self.output_dir.glob("*/*.pdf")) if self.output_dir.is_dir() else []
        return {
            "token": self.token_exists(),
            "receipts": len(receipts),
            "date_from": min(dated).strftime("%Y-%m-%d") if dated else "",
            "date_to": max(dated).strftime("%Y-%m-%d") if dated else "",
            "total": round(sum(receipt_total(item) for item in receipts), 2),
            "pdfs": len(pdfs),
            "last_fetch": max((path.stat().st_mtime for path in files), default=0.0),
            "yearly": sorted(yearly.values(), key=lambda row: row["year"], reverse=True),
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

    def warranty_rows(self) -> list[dict]:
        self.refresh()
        with self._lock:
            signature = (self._signature, self._warranty_overrides_mtime())
            if self._warranty_signature == signature:
                return self._warranty_rows
            overrides = load_overrides(self.warranty_overrides_path)
            rows = build_warranty_rows(
                self.receipts, self.output_dir, overrides=overrides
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
