import tempfile
import unittest
from pathlib import Path

from lidl.warranty import build_warranty_rows, classify_item, rule_catalog

KNIFE_HTML = """<html><body><pre>
<span class="purchase_list">
<span id="purchase_list_line_1" class="article" data-art-id="0544981" data-art-quantity="1" data-unit-price="1499,00" data-tax-type="A" data-art-description="HÚSKÉS KÉS">HÚSKÉS KÉS 1499  A00</span>
</span>
</pre></body></html>"""

SODASTREAM_HTML = """<html><body><pre>
<span class="purchase_list">
<span id="purchase_list_line_1" class="article" data-art-id="0537819" data-art-quantity="1" data-unit-price="14999,00" data-tax-type="C" data-art-description="SODASTREAM' '0537819">SODASTREAM 14999  C00</span>
</span>
</pre></body></html>"""


class ClassifyItemTests(unittest.TestCase):
    def test_huskes_kes_is_recognized(self) -> None:
        result = classify_item("HÚSKÉS KÉS")
        self.assertIsNotNone(result)
        interpretation, confidence, category = result
        self.assertEqual(interpretation, "Konyhai kés")
        self.assertEqual(confidence, "Biztos")
        self.assertEqual(category, "Kéziszerszám")

    def test_plain_knife_is_recognized(self) -> None:
        for name in ("KÉS", "KÉSEK", "KÉS 20 CM"):
            with self.subTest(name=name):
                result = classify_item(name)
                self.assertIsNotNone(result)
                self.assertEqual(result[0], "Kés")

    def test_sodastream_is_recognized(self) -> None:
        for name in ("SODASTREAM", "SODASTREAM' '0537819", "SZÓDAGÉP"):
            with self.subTest(name=name):
                result = classify_item(name)
                self.assertIsNotNone(result)
                self.assertEqual(result[0], "Szódagép (SodaStream)")
                self.assertEqual(result[1], "Biztos")
                self.assertEqual(result[2], "Háztartási gép")

    def test_trestle_is_recognized(self) -> None:
        for name in ("ALÁTÁMASZT", "ALÁTÁMASZT' '0483136"):
            with self.subTest(name=name):
                result = classify_item(name)
                self.assertIsNotNone(result)
                self.assertEqual(result[0], "Alátámasztó bak (Parkside)")
                self.assertEqual(result[1], "Biztos")
                self.assertEqual(result[2], "Szerszám")

    def test_keszlet_abbreviations_are_not_knives(self) -> None:
        cases = {
            "FAFÚRÓ KÉS": "Fafúrókészlet",
            "SPAKLI KÉS": "Spakli",
            "KAMPÓ KÉSZ": "Kampókészlet",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                result = classify_item(name)
                self.assertIsNotNone(result)
                self.assertEqual(result[0], expected)

    def test_keszlet_words_do_not_match_knife_rule(self) -> None:
        for name in ("BITKÉSZLET", "ECSETKÉSZL", "VÁGÓKÉSZL", "MUNKKESZTY"):
            with self.subTest(name=name):
                result = classify_item(name)
                if result is not None:
                    self.assertNotEqual(result[0], "Kés")


class RuleCatalogTests(unittest.TestCase):
    def test_catalog_contains_all_rule_groups(self) -> None:
        catalog = rule_catalog()
        self.assertGreater(catalog["counts"]["specific"], 0)
        self.assertGreater(catalog["counts"]["broad"], 0)
        self.assertGreater(catalog["counts"]["excludes"], 0)
        self.assertGreater(catalog["counts"]["pre_excludes"], 0)
        self.assertGreater(catalog["counts"]["clothing"], 0)

    def test_catalog_rows_have_display_fields(self) -> None:
        catalog = rule_catalog()
        for group in ("specific", "broad"):
            for row in catalog[group]:
                self.assertEqual(
                    set(row),
                    {"pattern", "interpretation", "confidence", "category"},
                )
                self.assertTrue(row["pattern"])
                self.assertTrue(row["interpretation"])
                self.assertIn(row["confidence"], ("Biztos", "Valószínű", "Bizonytalan"))

    def test_catalog_contains_known_rules(self) -> None:
        catalog = rule_catalog()
        specific = {row["pattern"] for row in catalog["specific"]}
        broad = {row["pattern"] for row in catalog["broad"]}
        self.assertIn("keselezo", specific)
        self.assertIn("huskes|konyhakes|pecsenyekes|szakacskes|zoldsegkes", specific)
        self.assertIn("furesz", broad)
        self.assertIn("csiszolo?pa", catalog["excludes"])
        self.assertIn("pizsama", catalog["clothing"]["keywords"])


class BuildWarrantyRowsTests(unittest.TestCase):
    def test_huskes_kes_appears_in_warranty_rows(self) -> None:
        receipt = {
            "id": "RX-KES-001",
            "date": "2026-12-04T10:00:00",
            "htmlPrintedReceipt": KNIFE_HTML,
            "store": {"name": "Lidl Budapest"},
        }
        with tempfile.TemporaryDirectory() as directory:
            rows = build_warranty_rows([receipt], Path(directory))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["original"], "HÚSKÉS KÉS")
        self.assertEqual(row["interpretation"], "Konyhai kés")
        self.assertEqual(row["article_id"], "0544981")
        self.assertEqual(row["price"], 1499.0)
        self.assertEqual(row["status"], "Aktív")

    def test_sodastream_appears_in_warranty_rows(self) -> None:
        receipt = {
            "id": "RX-SODA-001",
            "date": "2026-12-08T17:19:35",
            "htmlPrintedReceipt": SODASTREAM_HTML,
            "store": {"name": "Tatabánya, Győri út"},
        }
        with tempfile.TemporaryDirectory() as directory:
            rows = build_warranty_rows([receipt], Path(directory))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["original"], "SODASTREAM")
        self.assertEqual(row["interpretation"], "Szódagép (SodaStream)")
        self.assertEqual(row["article_id"], "0537819")
        self.assertEqual(row["price"], 14999.0)
        self.assertEqual(row["status"], "Aktív")


if __name__ == "__main__":
    unittest.main()
