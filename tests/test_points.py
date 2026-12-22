"""Lidl Pontok: nyugta-statisztika és az API-hívás offline tesztjei."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lidl.api import ApiError, LidlClient, refresh_pending_points  # noqa: E402
from lidl.auth import TokenStore  # noqa: E402
from lidl.points import (  # noqa: E402
    SNAPSHOT_FILENAME,
    build_snapshot,
    earned_stats,
    expiry_batches,
    latest_store_code,
    load_snapshot,
    pending_credit_due,
    points_model,
    remaining_expiries,
    reward_rows,
    save_snapshot,
)


def make_receipt(day: str, points: int, available: bool, stamp: str, store: str = "HU0353") -> dict:
    return {
        "date": f"{day}T18:00:00",
        "store": {"id": store},
        "totalAmount": 1000.0,
        "collectingModel": {
            "points": points,
            "pointsDate": stamp,
            "arePointsAvailable": available,
        },
    }


class EarnedStatsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.receipts = [
            make_receipt("2026-07-02", 48, True, "2028-07-01T00:00:00Z"),
            make_receipt("2026-07-10", 144, True, "2028-07-09T00:00:00Z"),
            make_receipt("2026-08-05", 100, True, "2028-08-04T00:00:00Z"),
            make_receipt("2026-11-12", 110, False, "2026-11-13T00:00:00Z"),
            {"date": "2026-01-01T10:00:00", "totalAmount": 500.0},
        ]

    def test_totals(self) -> None:
        stats = earned_stats(self.receipts)
        self.assertEqual(stats["total"], 402)
        self.assertEqual(stats["available"], 292)
        self.assertEqual(stats["pending"], 110)
        self.assertEqual(stats["receipts"], 4)
        self.assertEqual(stats["first"], "2026-07-02")
        self.assertEqual(stats["last"], "2026-11-12")

    def test_monthly_and_expiry(self) -> None:
        stats = earned_stats(self.receipts)
        self.assertEqual(
            stats["monthly"],
            [
                {"month": "2026-07", "points": 192, "receipts": 2},
                {"month": "2026-08", "points": 100, "receipts": 1},
                {"month": "2026-11", "points": 110, "receipts": 1},
            ],
        )
        # Csak a már jóváírt pontok kerülnek a lejárati bontásba.
        self.assertEqual(
            stats["expiring"],
            [{"month": "2028-07", "points": 192}, {"month": "2028-08", "points": 100}],
        )
        self.assertEqual(stats["pending_dates"], [{"date": "2026-11-13", "points": 110}])

    def test_empty(self) -> None:
        stats = earned_stats([])
        self.assertEqual(stats["total"], 0)
        self.assertIsNone(stats["first"])
        self.assertEqual(stats["monthly"], [])

    def test_points_model_ignores_garbage(self) -> None:
        self.assertEqual(points_model({"collectingModel": "x"}), {})
        self.assertEqual(points_model({}), {})


class StoreAndRewardsTests(unittest.TestCase):
    def test_latest_store_code(self) -> None:
        receipts = [
            make_receipt("2026-07-02", 1, True, "2028-07-01T00:00:00Z", store="HU0101"),
            make_receipt("2026-09-02", 1, True, "2028-09-01T00:00:00Z", store="HU0353"),
        ]
        self.assertEqual(latest_store_code(receipts), "HU0353")
        self.assertIsNone(latest_store_code([]))

    def test_reward_rows(self) -> None:
        model = {
            "rewards": [
                {"points": 520, "summary": "Turmixgép", "discountTitle": "-40%", "id": "A"},
                {"points": 0, "summary": "Ingyenes", "id": "B"},
                {"points": 240, "summary": "Aprító", "discountTitle": "-40%", "id": "C"},
            ]
        }
        rows = reward_rows(model)
        self.assertEqual([row["id"] for row in rows], ["C", "A"])
        self.assertEqual(rows[0]["points"], 240)


class SnapshotTests(unittest.TestCase):
    def test_build_and_roundtrip(self) -> None:
        receipts = [make_receipt("2026-07-02", 48, True, "2028-07-01T00:00:00Z")]
        model = {
            "availablePoints": 40,
            "storeId": "HU0353",
            "rewards": [
                {"points": 240, "summary": "Aprító", "discountTitle": "-40%", "id": "R1"}
            ],
        }
        snapshot = build_snapshot(model, receipts)
        self.assertEqual(snapshot["balance"], 40)
        self.assertEqual(snapshot["store_id"], "HU0353")
        self.assertEqual(snapshot["earned"]["total"], 48)
        self.assertEqual(snapshot["expiry"]["months"][0]["points"], 40)
        self.assertEqual(snapshot["rewards"][0]["title"], "Aprító")
        self.assertIn("updated_at", snapshot)

        with tempfile.TemporaryDirectory(prefix="lidl-snapshot-") as tmp:
            path = Path(tmp) / SNAPSHOT_FILENAME
            save_snapshot(path, snapshot)
            loaded = load_snapshot(path)
        self.assertEqual(loaded, snapshot)

    def test_load_missing_and_broken(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lidl-snapshot-") as tmp:
            path = Path(tmp) / SNAPSHOT_FILENAME
            self.assertEqual(load_snapshot(path), {})
            path.write_text("{ ez nem json", encoding="utf-8")
            self.assertEqual(load_snapshot(path), {})
            path.write_text('["lista"]', encoding="utf-8")
            self.assertEqual(load_snapshot(path), {})


class ExpiryTests(unittest.TestCase):
    def test_pending_expiry_is_estimated_from_purchase_date(self) -> None:
        receipts = [
            make_receipt("2026-07-02", 48, True, "2028-07-01T00:00:00Z"),
            make_receipt("2026-11-12", 110, False, "2026-11-13T00:00:00Z"),
        ]
        batches = expiry_batches(receipts)
        self.assertEqual([batch["expiry"] for batch in batches], ["2028-07-01", "2028-11-11"])
        self.assertFalse(batches[0]["estimated"])
        self.assertTrue(batches[1]["estimated"])

    def test_batches_ignore_zero_points(self) -> None:
        receipts = [make_receipt("2026-07-02", 0, True, "2028-07-01T00:00:00Z")]
        self.assertEqual(expiry_batches(receipts), [])

    def test_fifo_trim_keeps_the_newest_points(self) -> None:
        receipts = [
            make_receipt("2026-07-02", 48, True, "2028-07-01T00:00:00Z"),
            make_receipt("2026-08-02", 100, True, "2028-08-01T00:00:00Z"),
            make_receipt("2026-09-02", 200, True, "2028-09-01T00:00:00Z"),
        ]
        plan = remaining_expiries(expiry_batches(receipts), 150)
        self.assertEqual(plan["total_earned"], 348)
        self.assertEqual(plan["dropped"], 198)
        self.assertEqual(plan["remaining"], 150)
        self.assertEqual(
            [(row["month"], row["points"]) for row in plan["months"]], [("2028-09", 150)]
        )

    def test_balance_above_earned_is_surplus(self) -> None:
        receipts = [make_receipt("2026-07-02", 100, True, "2028-07-01T00:00:00Z")]
        plan = remaining_expiries(expiry_batches(receipts), 150)
        self.assertEqual(plan["dropped"], 0)
        self.assertEqual(plan["surplus"], 50)
        self.assertEqual(plan["remaining"], 100)

    def test_empty_plan(self) -> None:
        plan = remaining_expiries([], 0)
        self.assertEqual(plan["months"], [])
        self.assertEqual(plan["remaining"], 0)


class FakeResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status
        self.headers = {"Content-Type": "application/json"}
        self.text = json.dumps(payload)

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise AssertionError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, post_payload: dict, get_payload: dict | None = None) -> None:
        self.post_payload = post_payload
        self.get_payload = get_payload or {}
        self.calls: list[tuple[str, str, dict]] = []

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append(("GET", url, {}))
        return FakeResponse(self.get_payload)

    def post(self, url, headers=None, params=None, json=None, timeout=None):
        self.calls.append(("POST", url, json or {}))
        return FakeResponse(self.post_payload)


class PointsApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lidl-points-")
        path = Path(self._tmp.name) / "token_HU.json"
        path.write_text(
            json.dumps(
                {
                    "refresh_token": "r",
                    "access_token": "a",
                    "expires_at": 9999999999,
                    "country": "HU",
                    "language": "hu",
                }
            ),
            encoding="utf-8",
        )
        self.store = TokenStore(path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_points_payload(self) -> None:
        session = FakeSession({"collectingModel": {"availablePoints": 7209, "rewards": []}})
        client = LidlClient(self.store, session=session)
        model = client.points("HU0353")
        self.assertEqual(model["availablePoints"], 7209)
        self.assertEqual(model["storeId"], "HU0353")
        method, url, payload = session.calls[-1]
        self.assertEqual(method, "POST")
        self.assertIn("/home/logged", url)
        self.assertEqual(payload["storeId"], "HU0353")
        self.assertEqual(
            payload["modules"], [{"moduleName": "collectingModel", "aggregateVersion": 1}]
        )

    def test_points_without_module_raises(self) -> None:
        client = LidlClient(self.store, session=FakeSession({"error_collectingModel-1": {}}))
        with self.assertRaises(ApiError):
            client.points("HU0353")

    def test_default_store_id(self) -> None:
        session = FakeSession(post_payload={}, get_payload={"stores": [{"storeKey": "HU0101"}]})
        client = LidlClient(self.store, session=session)
        self.assertEqual(client.default_store_id(), "HU0101")


class PendingRefreshClient:
    def __init__(self, details: dict) -> None:
        self.details = details
        self.calls: list[str] = []

    def ticket(self, ticket_id: str) -> dict:
        self.calls.append(ticket_id)
        value = self.details[ticket_id]
        if isinstance(value, Exception):
            raise value
        return value


class PendingCreditRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lidl-pending-")
        self.dir = Path(self._tmp.name)
        self.now = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_receipt(
        self, rid: str, day: str, points: int, stamp: str, available: bool
    ) -> dict:
        data = {
            "id": rid,
            "date": day,
            "store": {"id": "HU0189"},
            "totalAmount": 1000.0,
            "collectingModel": {
                "points": points,
                "pointsDate": stamp,
                "arePointsAvailable": available,
            },
        }
        (self.dir / f"{rid}.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        return data

    def load(self, rid: str) -> dict:
        return json.loads((self.dir / f"{rid}.json").read_text(encoding="utf-8"))

    def test_pending_credit_due(self) -> None:
        due = {"points": 86, "pointsDate": "2026-11-10T00:00:00Z", "arePointsAvailable": False}
        future = {"points": 86, "pointsDate": "2026-12-23T00:00:00Z", "arePointsAvailable": False}
        available = {"points": 86, "pointsDate": "2028-11-08T00:00:00Z", "arePointsAvailable": True}
        zero = {"points": 0, "pointsDate": "2026-11-10T00:00:00Z", "arePointsAvailable": False}
        self.assertTrue(pending_credit_due(due, self.now))
        self.assertFalse(pending_credit_due(future, self.now))
        self.assertFalse(pending_credit_due(available, self.now))
        self.assertFalse(pending_credit_due(zero, self.now))
        self.assertFalse(pending_credit_due({}, self.now))

    def test_refreshes_only_due_pending_receipts(self) -> None:
        self.write_receipt("OLD", "2026-11-09T17:06:28", 86, "2026-11-10T00:00:00Z", False)
        self.write_receipt("NEW", "2026-12-21T13:57:39", 382, "2026-12-23T00:00:00Z", False)
        self.write_receipt("OK", "2026-11-13T17:52:48", 396, "2028-11-12T00:00:00Z", True)
        updated = {
            "id": "OLD",
            "date": "2026-11-09T17:06:28",
            "store": {"id": "HU0189"},
            "totalAmount": 8599.0,
            "collectingModel": {
                "points": 86,
                "pointsDate": "2028-11-08T00:00:00Z",
                "arePointsAvailable": True,
            },
        }
        client = PendingRefreshClient({"OLD": updated})
        result = refresh_pending_points(client, self.dir, now=self.now, delay=0)
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["refreshed"], 1)
        self.assertEqual(result["updated_ids"], ["OLD"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(client.calls, ["OLD"])
        self.assertTrue(self.load("OLD")["collectingModel"]["arePointsAvailable"])
        self.assertEqual(self.load("OLD")["collectingModel"]["pointsDate"], "2028-11-08T00:00:00Z")
        self.assertFalse(self.load("NEW")["collectingModel"]["arePointsAvailable"])

    def test_api_still_pending_does_not_overwrite_file(self) -> None:
        original = self.write_receipt(
            "DUE", "2026-11-09T17:06:28", 86, "2026-11-10T00:00:00Z", False
        )
        still_pending = json.loads(json.dumps(original))
        client = PendingRefreshClient({"DUE": still_pending})
        result = refresh_pending_points(client, self.dir, now=self.now, delay=0)
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["refreshed"], 0)
        self.assertEqual(self.load("DUE"), original)

    def test_api_error_is_reported_and_file_kept(self) -> None:
        original = self.write_receipt(
            "DUE", "2026-11-09T17:06:28", 86, "2026-11-10T00:00:00Z", False
        )
        client = PendingRefreshClient({"DUE": ApiError("HTTP 404")})
        result = refresh_pending_points(client, self.dir, now=self.now, delay=0)
        self.assertEqual(result["refreshed"], 0)
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("DUE", result["errors"][0][0])
        self.assertEqual(self.load("DUE"), original)


if __name__ == "__main__":
    unittest.main()
