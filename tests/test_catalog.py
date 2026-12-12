import tempfile
import unittest
from datetime import date
from pathlib import Path

from lidl.catalog import (
    CATEGORY_OPTIONS,
    catalog_counts,
    category_options,
    clean_item_name,
    load_catalog,
    matching_rows,
    save_catalog,
    suggest_entry,
    sync_catalog,
    valid_category,
)
from lidl.categories import FOOD, NON_FOOD, classify_food
from lidl.receipt import parse_items
from lidl.warranty import build_warranty_rows, warranty_row_key

SODA_HTML = """<html><body><pre>
<span class="purchase_list">
<span class="article" data-art-id="0537819" data-art-quantity="1" data-unit-price="14999,00" data-tax-type="C" data-art-description="SODASTREAM' '0537819">SODASTREAM 14999  C00</span>
<span class="article" data-art-id="0002023" data-art-quantity="1" data-unit-price="50,00" data-tax-type="C" data-art-description="Visszav.díj BF 1db">Visszav.díj BF 1db 50  C00</span>
</span>
</pre></body></html>"""

APPLE_HTML = """<html><body><pre>
<span class="purchase_list">
<span class="article" data-art-id="0080245" data-art-quantity="1" data-unit-price="499,00" data-tax-type="A" data-art-description="ALMA, IDARED KG">ALMA, IDARED KG 499  A00</span>
</span>
</pre></body></html>"""

CLOTHING_HTML = """<html><body><pre>
<span class="purchase_list">
<span class="article" data-art-id="0487459" data-art-quantity="1" data-unit-price="3499,00" data-tax-type="C" data-art-description="F PIZSAMA' '0487459">F PIZSAMA 3499  C00</span>
</span>
</pre></body></html>"""


def receipt(receipt_id: str, day: str, html: str, total: float) -> dict:
    return {
        "id": receipt_id,
        "date": f"{day}T12:00:00",
        "totalAmount": total,
        "htmlPrintedReceipt": html,
        "store": {"name": "Teszt bolt"},
    }


class CleanNameTests(unittest.TestCase):
    def test_removes_quoted_and_plain_article_id(self) -> None:
        cases = [
            ("SODASTREAM' '0537819", "0537819", "SODASTREAM"),
            ("HÚSKÉS KÉS' '0544981", "0544981", "HÚSKÉS KÉS"),
            ("METSZŐOLLÓ 0374135", "0374135", "METSZŐOLLÓ"),
            ("F PIZSAMA ' '0487459", "0487459", "F PIZSAMA"),
            ("FÁNK, TÖLTÖTT", "0000000", "FÁNK, TÖLTÖTT"),
        ]
        for raw, article_id, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(clean_item_name(raw, article_id), expected)

    def test_keeps_name_without_article_id(self) -> None:
        self.assertEqual(clean_item_name("ALMA"), "ALMA")


class SuggestEntryTests(unittest.TestCase):
    def test_known_technical_item_is_suggested(self) -> None:
        entry = suggest_entry("0537819", "SODASTREAM' '0537819", "2026-12-08")
        self.assertEqual(entry["name"], "Szódagép (SodaStream)")
        self.assertEqual(entry["food"], NON_FOOD)
        self.assertTrue(entry["technical"])
        self.assertEqual(entry["warranty_years"], 3)
        self.assertEqual(entry["category"], "Háztartási gép")
        self.assertEqual(entry["status"], "pending")
        self.assertEqual(entry["aliases"], ["SODASTREAM' '0537819"])
        self.assertEqual(entry["suggested"]["name"], "Szódagép (SodaStream)")

    def test_unknown_food_is_suggested_as_non_warranty(self) -> None:
        entry = suggest_entry("0080245", "ALMA, IDARED KG", "2026-12-08")
        self.assertEqual(entry["food"], FOOD)
        self.assertFalse(entry["technical"])
        self.assertEqual(entry["warranty_years"], 0)
        self.assertEqual(entry["status"], "pending")


class SyncCatalogTests(unittest.TestCase):
    def test_new_ids_are_pending_and_special_lines_are_skipped(self) -> None:
        catalog = {"version": 1, "articles": {}}
        changed = sync_catalog(
            catalog,
            [
                receipt("R1", "2026-12-08", SODA_HTML, 15049),
                receipt("R2", "2026-12-08", APPLE_HTML, 499),
            ],
        )
        self.assertTrue(changed)
        self.assertEqual(set(catalog["articles"]), {"0537819", "0080245"})
        self.assertEqual(catalog["articles"]["0537819"]["status"], "pending")
        self.assertEqual(catalog["articles"]["0080245"]["status"], "pending")

    def test_bootstrap_marks_existing_as_approved(self) -> None:
        catalog = {"version": 1, "articles": {}}
        sync_catalog(
            catalog,
            [receipt("R1", "2026-12-08", SODA_HTML, 15049)],
            bootstrap_approved=True,
        )
        entry = catalog["articles"]["0537819"]
        self.assertEqual(entry["status"], "approved")
        self.assertEqual(entry["source"], "bootstrap")

    def test_existing_id_gets_alias_but_keeps_status(self) -> None:
        catalog = {
            "version": 1,
            "articles": {
                "0537819": suggest_entry("0537819", "SODASTREAM", "2026-12-01")
            },
        }
        catalog["articles"]["0537819"]["status"] = "approved"
        changed = sync_catalog(
            catalog,
            [receipt("R1", "2026-12-08", SODA_HTML, 15049)],
        )
        self.assertTrue(changed)
        entry = catalog["articles"]["0537819"]
        self.assertEqual(entry["status"], "approved")
        self.assertIn("SODASTREAM' '0537819", entry["aliases"])
        self.assertEqual(entry["last_seen"], "2026-12-08")

    def test_deposit_and_non_positive_lines_are_skipped(self) -> None:
        catalog = {"version": 1, "articles": {}}
        sync_catalog(
            catalog,
            [receipt("R1", "2026-12-08", SODA_HTML, 15049)],
        )
        self.assertNotIn("0002023", catalog["articles"])

    def test_roundtrip(self) -> None:
        catalog = {"version": 1, "articles": {"1": suggest_entry("1", "ALMA")}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "catalog.json"
            save_catalog(path, catalog)
            loaded = load_catalog(path)
        self.assertEqual(loaded["articles"]["1"]["food"], FOOD)


class WarrantyCatalogTests(unittest.TestCase):
    def _catalog(self, **overrides) -> dict:
        entry = suggest_entry("0537819", "SODASTREAM' '0537819", "2026-12-08")
        entry.update(overrides)
        return {"version": 1, "articles": {"0537819": entry}}

    def test_approved_catalog_entry_is_used(self) -> None:
        receipt_data = receipt("R1", "2026-12-08", SODA_HTML, 15049)
        catalog = self._catalog(
            status="approved", name="SodaStream szódagép", warranty_years=3
        )
        with tempfile.TemporaryDirectory() as directory:
            rows = build_warranty_rows(
                [receipt_data], Path(directory), catalog=catalog
            )
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["original"], "SODASTREAM")
        self.assertEqual(row["interpretation"], "SodaStream szódagép")
        self.assertEqual(row["catalog_status"], "approved")
        self.assertEqual(row["warranty_years"], 3)
        self.assertEqual(row["expiry"], date(2029, 12, 8))

    def test_pending_catalog_entry_is_provisional(self) -> None:
        receipt_data = receipt("R1", "2026-12-08", SODA_HTML, 15049)
        catalog = self._catalog(status="pending")
        with tempfile.TemporaryDirectory() as directory:
            rows = build_warranty_rows(
                [receipt_data], Path(directory), catalog=catalog
            )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["catalog_status"], "pending")

    def test_zero_warranty_years_is_skipped(self) -> None:
        receipt_data = receipt("R1", "2026-12-08", SODA_HTML, 15049)
        catalog = self._catalog(status="approved", warranty_years=0)
        with tempfile.TemporaryDirectory() as directory:
            rows = build_warranty_rows(
                [receipt_data], Path(directory), catalog=catalog
            )
        self.assertEqual(rows, [])

    def test_rejected_catalog_entry_is_skipped(self) -> None:
        receipt_data = receipt("R1", "2026-12-08", SODA_HTML, 15049)
        catalog = self._catalog(status="rejected")
        with tempfile.TemporaryDirectory() as directory:
            rows = build_warranty_rows(
                [receipt_data], Path(directory), catalog=catalog
            )
        self.assertEqual(rows, [])

    def test_food_catalog_entry_never_appears(self) -> None:
        receipt_data = receipt("R1", "2026-12-08", APPLE_HTML, 499)
        catalog = {
            "version": 1,
            "articles": {
                "0080245": {
                    **suggest_entry("0080245", "ALMA, IDARED KG", "2026-12-08"),
                    "status": "approved",
                    "food": FOOD,
                    "technical": True,
                    "warranty_years": 3,
                    "category": "Szerszám",
                }
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            rows = build_warranty_rows(
                [receipt_data], Path(directory), catalog=catalog
            )
        self.assertEqual(rows, [])

    def test_non_technical_warranty_item_uses_catalog_years(self) -> None:
        receipt_data = receipt("R1", "2026-12-08", CLOTHING_HTML, 3499)
        catalog = {
            "version": 1,
            "articles": {
                "0487459": {
                    **suggest_entry("0487459", "F PIZSAMA' '0487459", "2026-12-08"),
                    "status": "approved",
                    "name": "Pizsama",
                    "food": NON_FOOD,
                    "technical": False,
                    "warranty_years": 2,
                    "category": "Ruházat",
                }
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            rows = build_warranty_rows(
                [receipt_data], Path(directory), catalog=catalog
            )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["warranty_years"], 2)
        self.assertEqual(rows[0]["expiry"], date(2028, 12, 8))
        self.assertEqual(rows[0]["category"], "Ruházat")

    def test_manual_override_still_wins(self) -> None:
        receipt_data = receipt("R1", "2026-12-08", SODA_HTML, 15049)
        item = parse_items(receipt_data)[0]
        key = warranty_row_key("R1", item)
        catalog = self._catalog(status="approved", name="SodaStream szódagép")
        with tempfile.TemporaryDirectory() as directory:
            rows = build_warranty_rows(
                [receipt_data],
                Path(directory),
                overrides={key: "Kézi név"},
                catalog=catalog,
            )
        self.assertEqual(rows[0]["interpretation"], "Kézi név")
        self.assertTrue(rows[0]["manual"])

    def test_without_catalog_falls_back_to_rules(self) -> None:
        receipt_data = receipt("R1", "2026-12-08", SODA_HTML, 15049)
        with tempfile.TemporaryDirectory() as directory:
            rows = build_warranty_rows([receipt_data], Path(directory))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["warranty_years"], 3)


class FoodCatalogTests(unittest.TestCase):
    def test_catalog_food_overrides_rules(self) -> None:
        catalog = {
            "version": 1,
            "articles": {
                "0080245": {
                    "food": NON_FOOD,
                    "status": "approved",
                }
            },
        }
        self.assertEqual(classify_food("ALMA", "0080245", catalog), NON_FOOD)
        self.assertEqual(classify_food("ALMA", "0080245"), FOOD)

    def test_pending_food_is_used_but_rejected_is_not(self) -> None:
        pending = {
            "version": 1,
            "articles": {"0080245": {"food": NON_FOOD, "status": "pending"}},
        }
        rejected = {
            "version": 1,
            "articles": {"0080245": {"food": NON_FOOD, "status": "rejected"}},
        }
        self.assertEqual(classify_food("ALMA", "0080245", pending), NON_FOOD)
        self.assertEqual(classify_food("ALMA", "0080245", rejected), FOOD)


class CatalogHelpersTests(unittest.TestCase):
    def test_category_options_include_custom_values(self) -> None:
        options = category_options(["Játék", "Szerszám", "  "])
        self.assertIn("Játék", options)
        self.assertEqual(options.count("Szerszám"), 1)
        self.assertEqual(options[0], "")
        self.assertEqual(valid_category("Játék", options), "Játék")
        self.assertEqual(valid_category("Összevissza", options), "")

    def test_suggested_category_is_from_closed_list(self) -> None:
        entry = suggest_entry("0537819", "SODASTREAM' '0537819")
        self.assertIn(entry["category"], CATEGORY_OPTIONS)

    def test_counts_and_matching_rows(self) -> None:
        catalog = {
            "version": 1,
            "articles": {
                "1": {**suggest_entry("1", "ALMA"), "status": "pending"},
                "2": {**suggest_entry("2", "SODASTREAM"), "status": "approved"},
            },
        }
        counts = catalog_counts(catalog)
        self.assertEqual(counts["pending"], 1)
        self.assertEqual(counts["approved"], 1)
        self.assertEqual(len(matching_rows(catalog, "pending")), 1)
        self.assertEqual(len(matching_rows(catalog, "all", "soda")), 1)


if __name__ == "__main__":
    unittest.main()
