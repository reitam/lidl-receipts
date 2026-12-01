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
import lidl.cli as cli  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest.mock import patch  # noqa: E402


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


class CmdFetchTests(unittest.TestCase):
    def args(self, **overrides) -> SimpleNamespace:
        base = {
            "country": "HU",
            "language": "hu",
            "no_auto_login": True,
            "json_only": False,
            "quality": 90,
        }
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_delta_fetch_builds_pdf_and_derived_files(self) -> None:
        stats = {"total": 3, "downloaded": 1, "skipped": 2, "errors": [], "new_ids": ["T9"]}
        with patch.object(cli, "_fetch_once", return_value=stats), patch.object(
            cli, "_render_receipts_by_id"
        ) as render, patch.object(cli, "refresh_derived") as derived, patch.object(
            cli, "refresh_points_snapshot", return_value={"balance": 1}
        ):
            self.assertEqual(cli.cmd_fetch(self.args()), 0)
        render.assert_called_once()
        derived.assert_called_once()

    def test_json_only_skips_derived_files(self) -> None:
        stats = {"total": 3, "downloaded": 1, "skipped": 2, "errors": [], "new_ids": ["T9"]}
        with patch.object(cli, "_fetch_once", return_value=stats), patch.object(
            cli, "_render_receipts_by_id"
        ) as render, patch.object(cli, "refresh_derived") as derived, patch.object(
            cli, "refresh_points_snapshot", return_value={"balance": 1}
        ):
            cli.cmd_fetch(self.args(json_only=True))
        render.assert_not_called()
        derived.assert_not_called()

    def test_nothing_new_means_no_derived_files(self) -> None:
        stats = {"total": 3, "downloaded": 0, "skipped": 3, "errors": [], "new_ids": []}
        with patch.object(cli, "_fetch_once", return_value=stats), patch.object(
            cli, "refresh_derived"
        ) as derived, patch.object(
            cli, "refresh_points_snapshot", return_value={"balance": 1}
        ):
            cli.cmd_fetch(self.args())
        derived.assert_not_called()

    def test_all_runs_derived_steps_only_once(self) -> None:
        args = self.args()
        seen: dict = {}

        def fake_fetch(passed_args):
            seen["json_only"] = passed_args.json_only
            return 0

        with patch.object(cli, "require_login"), patch.object(
            cli, "cmd_fetch", side_effect=fake_fetch
        ) as fetch, patch.object(cli, "cmd_render", return_value=0), patch.object(
            cli, "cmd_export", return_value=0
        ) as export, patch.object(cli, "cmd_warranty", return_value=0) as warranty:
            cli.cmd_all(args)
        fetch.assert_called_once()
        self.assertTrue(seen["json_only"])
        self.assertFalse(args.json_only)  # a kapcsoló visszaáll a hívás után
        export.assert_called_once()
        warranty.assert_called_once()


if __name__ == "__main__":
    unittest.main()
