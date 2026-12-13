import json
import tempfile
import unittest
from pathlib import Path

from lidl.shopping import ShoppingList


class ShoppingListTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lidl-shopping-")
        self.path = Path(self._tmp.name) / "shopping_list.json"
        self.shopping = ShoppingList(self.path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_add_and_persist(self) -> None:
        item = self.shopping.add("Tej", "zsíros")
        self.assertTrue(item["id"])
        self.assertEqual(item["name"], "Tej")
        self.assertEqual(self.shopping.count_active(), 1)
        reloaded = ShoppingList(self.path)
        self.assertEqual(reloaded.active()[0]["name"], "Tej")
        self.assertEqual(reloaded.active()[0]["note"], "zsíros")

    def test_duplicate_active_is_rejected(self) -> None:
        self.shopping.add("Tej")
        with self.assertRaises(ValueError):
            self.shopping.add("TEJ")
        self.assertEqual(self.shopping.count_active(), 1)

    def test_done_item_can_be_added_again(self) -> None:
        item = self.shopping.add("Tej")
        self.shopping.toggle(item["id"])
        self.shopping.add("Tej")
        self.assertEqual(self.shopping.count_active(), 1)
        self.assertEqual(self.shopping.count_done(), 1)

    def test_toggle_and_clear_done(self) -> None:
        first = self.shopping.add("Tej")
        self.shopping.add("Kenyér")
        self.assertTrue(self.shopping.toggle(first["id"]))
        self.assertEqual(self.shopping.count_active(), 1)
        self.assertEqual(self.shopping.count_done(), 1)
        self.assertEqual(self.shopping.clear_done(), 1)
        self.assertEqual(self.shopping.count_done(), 0)
        self.assertEqual(self.shopping.count_active(), 1)

    def test_update_name_and_note(self) -> None:
        item = self.shopping.add("Tej")
        updated = self.shopping.update(item["id"], "Tej 2,8%", "zsíros")
        self.assertIsNotNone(updated)
        self.assertEqual(updated["name"], "Tej 2,8%")
        self.assertEqual(updated["note"], "zsíros")
        reloaded = ShoppingList(self.path)
        self.assertEqual(reloaded.active()[0]["note"], "zsíros")

    def test_update_rejects_duplicate_active_name(self) -> None:
        self.shopping.add("Tej")
        other = self.shopping.add("Alma")
        with self.assertRaises(ValueError):
            self.shopping.update(other["id"], "TEJ", "piros")

    def test_update_missing_item_returns_none(self) -> None:
        self.assertIsNone(self.shopping.update("nincs-ilyen", "Tej", ""))

    def test_delete(self) -> None:
        item = self.shopping.add("Tej")
        self.assertTrue(self.shopping.delete(item["id"]))
        self.assertFalse(self.shopping.delete(item["id"]))
        self.assertEqual(self.shopping.count_active(), 0)

    def test_missing_and_invalid_file(self) -> None:
        self.assertEqual(self.shopping.active(), [])
        self.path.write_text("{invalid", encoding="utf-8")
        reloaded = ShoppingList(self.path)
        self.assertEqual(reloaded.active(), [])
        self.assertEqual(reloaded.add("Alma")["name"], "Alma")

    def test_empty_name_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.shopping.add("   ")

    def test_file_shape(self) -> None:
        self.shopping.add("Tej", "zsíros")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(len(data["items"]), 1)
        item = data["items"][0]
        self.assertEqual(set(item), {"id", "name", "note", "done"})

    def test_old_quantity_is_migrated_to_note(self) -> None:
        self.path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "items": [
                        {
                            "id": "abc",
                            "name": "Tej",
                            "quantity": "2 l",
                            "note": "zsíros",
                            "done": False,
                            "created_at": "2026-12-12T10:00:00",
                            "done_at": "",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        reloaded = ShoppingList(self.path)
        item = reloaded.active()[0]
        self.assertEqual(item["note"], "2 l · zsíros")
        self.assertEqual(set(item), {"id", "name", "note", "done"})
