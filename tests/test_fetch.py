"""fetch_all: új nyugták letöltése, kihagyás és a new_ids lista."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lidl.api import fetch_all  # noqa: E402


class FakeClient:
    def __init__(self, tickets: list[dict], details: dict[str, dict]) -> None:
        self.tickets = tickets
        self.details = details
        self.calls: list[str] = []

    def list_tickets(self) -> list[dict]:
        return list(self.tickets)

    def ticket(self, ticket_id: str) -> dict:
        self.calls.append(ticket_id)
        return dict(self.details[ticket_id])


class FetchAllTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lidl-fetch-")
        self.dir = Path(self._tmp.name)
        self.tickets = [{"id": "T1"}, {"id": "T2"}]
        self.details = {
            "T1": {"id": "T1", "date": "2026-07-02T10:00:00"},
            "T2": {"id": "T2", "date": "2026-07-03T10:00:00"},
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_downloads_and_reports_new_ids(self) -> None:
        stats = fetch_all(
            FakeClient(self.tickets, self.details), self.dir, delay=0, progress=lambda _m: None
        )
        self.assertEqual(stats["downloaded"], 2)
        self.assertEqual(stats["new_ids"], ["T1", "T2"])
        self.assertTrue((self.dir / "T1.json").is_file())
        self.assertTrue((self.dir / "T2.json").is_file())

    def test_second_run_skips_and_has_no_new_ids(self) -> None:
        client = FakeClient(self.tickets, self.details)
        fetch_all(client, self.dir, delay=0, progress=lambda _m: None)
        stats = fetch_all(client, self.dir, delay=0, progress=lambda _m: None)
        self.assertEqual(stats["downloaded"], 0)
        self.assertEqual(stats["skipped"], 2)
        self.assertEqual(stats["new_ids"], [])
        self.assertEqual(client.calls, ["T1", "T2"])

    def test_limit_and_errors(self) -> None:
        client = FakeClient(self.tickets, self.details)
        stats = fetch_all(client, self.dir, limit=1, delay=0, progress=lambda _m: None)
        self.assertEqual(stats["downloaded"], 1)
        self.assertEqual(stats["new_ids"], ["T1"])


if __name__ == "__main__":
    unittest.main()
