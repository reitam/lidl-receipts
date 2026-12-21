"""Webes felület és adatréteg tesztek (stdlib unittest + FastAPI TestClient)."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lidl.categories import classify_food
from lidl.jobs import JobManager
from lidl.web import app as web_app
from lidl.web.app import create_app
from lidl.web.data import ReceiptStore
from lidl.web.live import LiveSession, live_capability
from lidl.web.loginflow import LoginFlow, LoginFlowStore
from lidl.web.security import Auth, SESSION_COOKIE

from lidl.auth import AuthError, TokenStore

try:
    from fastapi.testclient import TestClient
except Exception:  # pragma: no cover - csak ha a fejlesztői csomag hiányzik
    TestClient = None

HTML = """<html><body><pre>
<span class="article" data-art-id="0446001" data-unit-price="11111,00" data-tax-type="C" data-art-description="AKK SAROKC">AKK SAROKC' '0446001  11&nbsp;111  C00</span>
<span class="article" data-art-id="7202195" data-unit-price="379,00" data-tax-type="C" data-art-description="NYERSSZEL.GOJI">NYERSSZEL.GOJI  379  C00</span>
</pre></body></html>"""


HTML_OTHER = """<html><body><pre>
<span class="article" data-art-id="1234567" data-unit-price="1499,00" data-tax-type="C" data-art-description="BOR">BOR  1&nbsp;499  C00</span>
</pre></body></html>"""

HTML_SODA = """<html><body><pre>
<span class="article" data-art-id="0537819" data-unit-price="14999,00" data-tax-type="C" data-art-description="SODASTREAM' '0537819">SODASTREAM 14999  C00</span>
</pre></body></html>"""


def receipt(
    receipt_id: str,
    date: str,
    amount: float,
    store: str = "Tatabánya, Szent Borbála utca",
    html: str = HTML,
) -> dict:
    return {
        "id": receipt_id,
        "date": date,
        "totalAmount": amount,
        "store": {"id": "HU0189", "name": store},
        "htmlPrintedReceipt": html,
        "codes": [],
    }


class WebTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lidl-test-")
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.output_dir = self.root / "nyugtak"
        receipts_dir = self.data_dir / "receipts" / "HU"
        receipts_dir.mkdir(parents=True)
        (self.output_dir / "2024").mkdir(parents=True)
        self.receipts = [
            receipt("T1", "2024-06-17T10:58:11", 19489.0),
            receipt("T2", "2024-11-28T09:00:00", 7999.0, "Siófok, Zamárdi utca", HTML_OTHER),
            receipt("T3", "2025-01-05T12:00:00", 1234.0, html=HTML_OTHER),
        ]
        for item in self.receipts:
            (receipts_dir / f"{item['id']}.json").write_text(
                json.dumps(item, ensure_ascii=False), encoding="utf-8"
            )
        (self.output_dir / "2024" / "dummy.pdf").write_bytes(b"%PDF-1.4")

        self.settings = {
            "country": "HU",
            "language": "hu",
            "app_version": "",
            "schedule": {"enabled": False, "time": "19:00", "weekdays": [0, 1, 2, 3, 4, 5, 6]},
            "ntfy": {"enabled": False, "url": "", "topic": "lidl", "token": "", "on_manual": False},
        }
        self.store = ReceiptStore(self.data_dir, self.output_dir)
        self.manager = JobManager(
            self.data_dir, self.output_dir, settings_loader=lambda: self.settings
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- adatréteg -----------------------------------------------------
    def test_stats_pdf_count_updates_when_new_pdf_arrives(self) -> None:
        self.assertEqual(self.store.stats(food_split=False)["pdfs"], 1)
        time.sleep(0.01)
        new_pdf = self.output_dir / "2024" / "new.pdf"
        new_pdf.write_bytes(b"%PDF-1.4")
        self.assertEqual(self.store.stats(food_split=False)["pdfs"], 2)
        time.sleep(0.01)
        new_pdf.unlink()
        self.assertEqual(self.store.stats(food_split=False)["pdfs"], 1)

    def test_store_stats_and_years(self) -> None:
        stats = self.store.stats()
        self.assertEqual(stats["receipts"], 3)
        self.assertEqual([row["year"] for row in stats["yearly"]], [2025, 2024])
        self.assertAlmostEqual(stats["total"], 28722.0)
        self.assertEqual(self.store.years(), [2025, 2024])
        self.assertIn("Tatabánya, Szent Borbála utca", self.store.stores())
        for row in stats["yearly"]:
            self.assertEqual(row["food"] + row["non_food"], round(row["total"]))

    def test_period_report_matches_yearly_stats(self) -> None:
        report = self.store.period_report("year")
        yearly = {row["year"]: row for row in self.store.stats()["yearly"]}
        self.assertEqual(len(report["buckets"]), len(yearly))
        for bucket in report["buckets"]:
            row = yearly[int(bucket["period"])]
            self.assertEqual(bucket["receipts"], row["count"])
            self.assertAlmostEqual(bucket["amount"], row["total"])
            self.assertEqual(bucket["food"], row["food"])
            self.assertEqual(bucket["non_food"], row["non_food"])

        # A havi bontás ugyanazokat a nyugta-végösszegeket adja.
        months = self.store.period_report("month")
        per_year: dict[str, float] = {}
        for bucket in months["buckets"]:
            per_year[bucket["period"][:4]] = (
                per_year.get(bucket["period"][:4], 0.0) + bucket["amount"]
            )
        for bucket in report["buckets"]:
            self.assertAlmostEqual(
                per_year[bucket["period"]], bucket["amount"]
            )

    def test_period_report_counts_receipts_without_items(self) -> None:
        # A BROKEN_HTML nyugtán nincs tétel, de a végösszege számít.
        broken = {
            "id": "BROKEN1",
            "date": "2024-12-31T10:00:00",
            "totalAmount": 5000.0,
            "ticketType": "BROKEN_HTML",
            "store": {"id": "HU0189", "name": "Tatabánya, Szent Borbála utca"},
        }
        path = self.data_dir / "receipts" / "HU" / "BROKEN1.json"
        path.write_text(json.dumps(broken, ensure_ascii=False), encoding="utf-8")
        self.store.refresh()

        status = self.store.stats(food_split=False)
        self.assertEqual(status["receipts"], 4)

        report = self.store.period_report("year")
        bucket = next(
            item for item in report["buckets"] if item["period"] == "2024"
        )
        self.assertEqual(bucket["receipts"], 3)
        self.assertEqual(bucket["lines"], 3)
        self.assertAlmostEqual(bucket["amount"], 32488.0)
        self.assertEqual(bucket["food"] + bucket["non_food"], round(bucket["amount"]))
        self.assertEqual(report["receipts"], 4)

    def test_period_report_allocates_line_totals_proportionally(self) -> None:
        # 2024: 19 489 + 7 999 Ft nyugta, 11 111 Ft Non Food és 1 878 Ft Food tétel.
        report = self.store.period_report("year")
        bucket = next(
            item for item in report["buckets"] if item["period"] == "2024"
        )
        expected_food = round(27488 * 1878 / 12989)
        self.assertEqual(bucket["food"], expected_food)
        self.assertEqual(bucket["non_food"], 27488 - expected_food)

    def test_search_is_accent_insensitive_and_searches_items(self) -> None:
        self.assertEqual(len(self.store.search("tatabanya")), 2)
        self.assertEqual([item["id"] for item in self.store.search("sarokc")], ["T1"])
        self.assertEqual([item["id"] for item in self.store.search("0446001")], ["T1"])
        self.assertEqual([item["id"] for item in self.store.search("siófok")], ["T2"])
        self.assertEqual([item["id"] for item in self.store.search("", 2025)], ["T3"])

        self.store.catalog()
        self.store.update_catalog_entry(
            "0446001",
            name="Alátámasztó bak (Parkside)",
            food="Non Food",
            technical=True,
            warranty_years=3,
            category="Szerszám",
            status="approved",
        )
        self.assertEqual(
            [item["id"] for item in self.store.search("alátámasztó bak")], ["T1"]
        )
        self.assertEqual(
            [row["art_id"] for row in self.store.search_items("alátámasztó bak")],
            ["0446001"],
        )

    def test_item_search_and_summary(self) -> None:
        rows = self.store.search_items("sarokc")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "AKK SAROKC")
        summary = self.store.item_summary(rows, "year")
        self.assertEqual(summary["lines"], 1)
        self.assertEqual(summary["receipts"], 1)
        self.assertAlmostEqual(summary["total"], 11111.0)
        self.assertAlmostEqual(summary["food"], 0.0)
        self.assertAlmostEqual(summary["non_food"], 11111.0)
        self.assertEqual([bucket["period"] for bucket in summary["buckets"]], ["2024"])

        rows = self.store.search_items("bor")
        self.assertEqual(len(rows), 2)
        summary = self.store.item_summary(rows, "month")
        self.assertEqual(summary["lines"], 2)
        self.assertEqual(summary["receipts"], 2)
        self.assertAlmostEqual(summary["total"], 2998.0)
        self.assertAlmostEqual(summary["food"], 2998.0)
        self.assertAlmostEqual(summary["non_food"], 0.0)
        self.assertEqual(
            [bucket["period"] for bucket in summary["buckets"]],
            ["2025-01", "2024-11"],
        )

    def test_food_classification(self) -> None:
        self.assertEqual(classify_food("AKK SAROKC"), "Non Food")
        self.assertEqual(classify_food("MOSÓSZER"), "Non Food")
        self.assertEqual(classify_food("RITMUS CIPŐ"), "Non Food")
        self.assertEqual(classify_food("CIPÓ"), "Food")
        self.assertEqual(classify_food("CSÁSZÁRBUCI"), "Food")

    def test_items_are_parsed_from_html(self) -> None:
        items = self.store.items(self.receipts[0])
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["art_id"], "0446001")
        self.assertEqual(items[0]["line_total"], 11111.0)

    # -- feladatkezelés ------------------------------------------------
    def test_job_validation_and_commands(self) -> None:
        self.assertIsNone(self.manager.build_command("nope"))
        self.assertIsNone(self.manager.build_command("wine"))
        job, error = self.manager.start("nope")
        self.assertIsNone(job)
        self.assertTrue(error)

    def test_job_runs_and_reports_error_without_receipts(self) -> None:
        # Üres adatmappával a warranty azonnal hibával tér vissza, de a
        # folyamatkezelésnek és a naplózásnak működnie kell.
        empty = self.root / "empty"
        manager = JobManager(empty, self.output_dir, settings_loader=lambda: self.settings)
        job, error = manager.start("warranty")
        self.assertIsNone(error)
        self.assertIsNotNone(job)
        for _ in range(120):
            if manager.get(job.id).status != "running":
                break
            time.sleep(0.1)
        finished = manager.get(job.id)
        self.assertEqual(finished.status, "error")
        self.assertTrue(finished.log_path.is_file())
        self.assertIn("Nincs letöltött nyugta", manager.log_text(finished))

    # -- bejelentkezés -------------------------------------------------
    def test_auth_handles_non_ascii_values(self) -> None:
        auth = Auth("jelszó")
        self.assertIsNone(auth.login("árvíztűrő"))
        self.assertIsNotNone(auth.login("jelszó"))
        self.assertFalse(auth.csrf_ok("árvíztűrő"))
        self.assertTrue(auth.csrf_ok(auth.csrf))

    def test_login_flow_rejects_state_mismatch(self) -> None:
        flows = LoginFlowStore(TokenStore(self.data_dir / "token_HU.json"))
        flow = flows.start("HU", "hu")
        self.assertIn("accounts.lidl.com", flow.url)
        with self.assertRaises(AuthError):
            flows.finish("com.lidlplus.app://callback?code=ABC123&state=wrong")
        self.assertIsNotNone(flows.current())

    # -- web -----------------------------------------------------------
    def test_notifier_flags_expired_token(self) -> None:
        settings = json.loads(json.dumps(self.settings))
        settings["ntfy"] = {
            "enabled": True,
            "url": "http://example.invalid",
            "topic": "lidl",
            "token": "",
            "on_manual": False,
        }
        notifier = web_app._make_notifier(self.store, lambda: settings)
        job = SimpleNamespace(
            status="error",
            source="schedule",
            label="Teljes frissítés",
            started_at=0.0,
            duration="2 s",
            output="Hiba: A Lidl elutasította a tokent (HTTP 401)",
        )
        with patch("lidl.web.app.send_notify") as mocked:
            notifier(job)
        self.assertTrue(mocked.called)
        title = mocked.call_args.args[1]
        self.assertIn("bejelentkezés", title.lower())

    def client(self, password: str = "") -> tuple["TestClient", Auth]:
        auth = Auth(password)
        app = create_app(
            self.store, self.manager, auth, lambda: self.settings, None
        )
        return TestClient(app), auth

    def test_live_session_state_and_capability(self) -> None:
        flow = LoginFlow(
            state="state",
            verifier="verifier",
            country="HU",
            language="hu",
            url="https://example.invalid/authorize",
            created_at=time.time(),
        )
        session = LiveSession(token="tok", flow=flow, mode="novnc")
        session.ws_ready = True
        session.set_status("waiting_login")
        snapshot = session.snapshot()
        self.assertTrue(snapshot["ready"])
        self.assertTrue(snapshot["can_advance"])
        self.assertTrue(session.matches("tok"))
        self.assertFalse(session.matches("other"))
        session.set_status("success", "kész")
        snapshot = session.snapshot()
        self.assertFalse(snapshot["can_advance"])
        self.assertEqual(snapshot["label"], "Sikeres bejelentkezés")

        with patch.dict(os.environ, {"LIDL_LIVE_LOGIN": "0"}):
            capability = live_capability()
            self.assertFalse(capability["available"])
            self.assertIn("ki van kapcsolva", capability["reason"])

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    def test_pages_render(self) -> None:
        client, _auth = self.client()
        paths = [
            "/health",
            "/",
            "/receipts",
            "/receipts?q=sarokc",
            "/items",
            "/items?q=sarokc",
            "/items?group=month&q=sarokc",
            "/reports",
            "/reports/warranty",
            "/reports/warranty/szabalyok",
            "/katalogus",
            "/bevasarlolista",
            "/settings",
            "/auth",
            "/jobs",
            "/receipts/T1",
            "/receipts/T1/preview",
            "/favicon.ico",
            "/static/favicon.svg",
        ]
        for path in paths:
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200, path)
        health = client.get("/health").json()
        self.assertEqual(health["receipts"], 3)
        self.assertEqual(health["version"], "2.6.6")
        self.assertIn("Termékek", client.get("/items").text)
        self.assertIn("<title>Lidl nyugták</title>", client.get("/items").text)
        self.assertIn("<title>Lidl nyugták</title>", client.get("/reports").text)
        self.assertIn("JPG letöltése", client.get("/receipts/T1").text)
        preview = client.get("/receipts/T1/preview")
        self.assertIn("BIZONYLAT MÁSOLAT", preview.text)
        self.assertIn("NEM ADÓÜGYI BIZONYLAT", preview.text)

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    def test_dashboard_last_sync_uses_last_successful_sync_job(self) -> None:
        started = datetime(2026, 12, 4, 20, 0, 3).timestamp()
        finished = datetime(2026, 12, 4, 20, 0, 11).timestamp()
        jobs = [
            {
                "id": "failed-sync",
                "action": "fetch",
                "label": "Napi szinkron",
                "source": "schedule",
                "status": "error",
                "returncode": 1,
                "started_at": finished + 120,
                "finished_at": finished + 128,
            },
            {
                "id": "warranty-later",
                "action": "warranty",
                "label": "Garancia kimutatás",
                "source": "manual",
                "status": "done",
                "returncode": 0,
                "started_at": finished + 60,
                "finished_at": finished + 66,
            },
            {
                "id": "sync-ok",
                "action": "fetch",
                "label": "Napi szinkron",
                "source": "schedule",
                "status": "done",
                "returncode": 0,
                "started_at": started,
                "finished_at": finished,
            },
        ]
        (self.data_dir / "jobs.json").write_text(
            json.dumps(jobs), encoding="utf-8"
        )
        manager = JobManager(
            self.data_dir, self.output_dir, settings_loader=lambda: self.settings
        )
        app = create_app(self.store, manager, Auth(), lambda: self.settings, None)
        page = TestClient(app).get("/").text
        self.assertIn("Utolsó sikeres szinkron", page)
        self.assertIn("2026-12-04 20:00", page)
        self.assertIn("ütemezett", page)
        self.assertNotIn("Utolsó letöltés", page)

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    def test_catalog_update_invalidates_food_index(self) -> None:
        self.store.catalog()
        before = [
            row for row in self.store.item_rows() if row["art_id"] == "1234567"
        ][0]
        self.assertEqual(before["category"], "Food")
        self.store.update_catalog_entry(
            "1234567",
            food="Non Food",
            technical=False,
            warranty_years=0,
            status="approved",
        )
        after = [
            row for row in self.store.item_rows() if row["art_id"] == "1234567"
        ][0]
        self.assertEqual(after["category"], "Non Food")

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    def test_catalog_approved_reset_returns_to_pending(self) -> None:
        client, auth = self.client()
        client.get("/katalogus")  # bootstrap
        entry = self.store.catalog()["articles"]["0446001"]
        self.assertEqual(entry["status"], "approved")

        approved = client.get("/katalogus?status=approved")
        self.assertIn('value="reset"', approved.text)
        self.assertNotIn('value="reject"', approved.text)

        response = client.post(
            "/katalogus/0446001",
            data={
                "csrf": auth.csrf,
                "status_filter": "approved",
                "q": "",
                "action": "reset",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        entry = self.store.catalog()["articles"]["0446001"]
        self.assertEqual(entry["status"], "pending")
        self.assertEqual(entry["approved_at"], "")
        self.assertIn("0446001", client.get("/katalogus?status=pending").text)

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    def test_food_category_forces_no_warranty(self) -> None:
        client, auth = self.client()
        client.get("/katalogus")  # bootstrap
        response = client.post(
            "/katalogus/1234567",
            data={
                "csrf": auth.csrf,
                "name": "Bor",
                "food": "Food",
                "technical": "1",
                "warranty_years": "3",
                "category": "Szerszám",
                "action": "approve",
                "status_filter": "approved",
                "q": "",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        entry = self.store.catalog()["articles"]["1234567"]
        self.assertEqual(entry["food"], "Food")
        self.assertFalse(entry["technical"])
        self.assertEqual(entry["warranty_years"], 0)
        self.assertEqual(entry["category"], "")

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    @patch("lidl.web.app.config.save_settings")
    def test_settings_custom_category_and_catalog_validation(self, save_mock) -> None:
        client, auth = self.client()
        response = client.post(
            "/settings/categories",
            data={"csrf": auth.csrf, "new_category": "Játék"},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Játék", response.text)
        self.assertIn("Játék", self.settings.get("catalog_categories", []))
        self.assertIn("Játék", client.get("/katalogus?status=approved").text)

        before = self.store.catalog()["articles"]["0446001"]["category"]
        invalid = client.post(
            "/katalogus/0446001",
            data={
                "csrf": auth.csrf,
                "name": "Akkus sarokcsiszoló",
                "food": "Non Food",
                "technical": "1",
                "warranty_years": "3",
                "category": "Összevissza",
                "action": "save",
                "status_filter": "approved",
                "q": "",
            },
            follow_redirects=True,
        )
        self.assertIn("Érvénytelen kategória", invalid.text)
        self.assertEqual(
            self.store.catalog()["articles"]["0446001"]["category"], before
        )

        removed = client.post(
            "/settings/categories",
            data={"csrf": auth.csrf, "remove_category": "Játék"},
            follow_redirects=True,
        )
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(self.settings.get("catalog_categories"), [])
        self.assertTrue(save_mock.called)

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    def test_shopping_list_flow(self) -> None:
        client, auth = self.client()
        page = client.get("/bevasarlolista")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Bevásárlólista", page.text)

        added = client.post(
            "/bevasarlolista/add",
            data={
                "csrf": auth.csrf,
                "name": "Tej",
                "note": "zsíros",
            },
            follow_redirects=True,
        )
        self.assertEqual(added.status_code, 200)
        self.assertIn("Tej", added.text)
        self.assertIn("zsíros", added.text)

        duplicate = client.post(
            "/bevasarlolista/add",
            data={"csrf": auth.csrf, "name": "TEJ", "note": ""},
            follow_redirects=True,
        )
        self.assertIn("már szerepel", duplicate.text)

        match = re.search(r"/bevasarlolista/([a-f0-9]+)/toggle", added.text)
        self.assertIsNotNone(match)
        item_id = match.group(1)
        edited = client.post(
            f"/bevasarlolista/{item_id}/edit",
            data={"csrf": auth.csrf, "name": "Tej 2,8%", "note": "félzsíros"},
            follow_redirects=True,
        )
        self.assertIn("Tétel módosítva", edited.text)
        self.assertIn("félzsíros", edited.text)
        self.assertIn("Tej 2,8%", edited.text)

        done = client.post(
            f"/bevasarlolista/{item_id}/toggle",
            data={"csrf": auth.csrf},
            follow_redirects=True,
        )
        self.assertIn("Megvéve", done.text)
        self.assertIn("shopping-done", done.text)
        self.assertIn("Megvásárolt", done.text)

        restored = client.post(
            f"/bevasarlolista/{item_id}/toggle",
            data={"csrf": auth.csrf},
            follow_redirects=True,
        )
        self.assertIn("Visszaállítva", restored.text)

        deleted = client.post(
            f"/bevasarlolista/{item_id}/delete",
            data={"csrf": auth.csrf},
            follow_redirects=True,
        )
        self.assertIn("Tétel törölve", deleted.text)

        client.post(
            "/bevasarlolista/add",
            data={"csrf": auth.csrf, "name": "Kenyér", "quantity": "", "note": ""},
            follow_redirects=True,
        )
        page = client.get("/bevasarlolista")
        match = re.search(r"/bevasarlolista/([a-f0-9]+)/toggle", page.text)
        self.assertIsNotNone(match)
        bread_id = match.group(1)
        client.post(
            f"/bevasarlolista/{bread_id}/toggle",
            data={"csrf": auth.csrf},
            follow_redirects=True,
        )
        cleared = client.post(
            "/bevasarlolista/clear-done",
            data={"csrf": auth.csrf},
            follow_redirects=True,
        )
        self.assertIn("megvásárolt tétel törölve", cleared.text)

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    def test_catalog_pending_approval_flow(self) -> None:
        client, auth = self.client()
        # Az első betöltés felépíti a katalógust a meglévő archívumból.
        first = client.get("/katalogus")
        self.assertEqual(first.status_code, 200)
        self.assertIn("Cikkszám-katalógus", first.text)

        # Új nyugta új cikkszámmal -> pending, nem automatikusan jóváhagyott.
        new_receipt = receipt(
            "T4", "2026-12-08T17:19:35", 14999.0, "Tatabánya, Győri út", HTML_SODA
        )
        receipts_dir = self.data_dir / "receipts" / "HU"
        (receipts_dir / "T4.json").write_text(
            json.dumps(new_receipt, ensure_ascii=False), encoding="utf-8"
        )

        pending = client.get("/katalogus?status=pending")
        self.assertIn("0537819", pending.text)
        self.assertIn("Jóváhagyásra vár", pending.text)
        self.assertIn('value="approve"', pending.text)
        self.assertIn('value="reject"', pending.text)
        self.assertNotIn('value="save"', pending.text)

        warranty = client.get("/reports/warranty?status=all")
        self.assertIn("SODASTREAM", warranty.text)
        self.assertIn("Új cikkszám", warranty.text)

        response = client.post(
            "/katalogus/0537819",
            data={
                "csrf": auth.csrf,
                "name": "SodaStream szódagép",
                "food": "Non Food",
                "technical": "1",
                "warranty_years": "3",
                "category": "Háztartási gép",
                "action": "approve",
                "status_filter": "pending",
                "q": "",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        catalog = self.store.catalog()
        entry = catalog["articles"]["0537819"]
        self.assertEqual(entry["status"], "approved")
        self.assertEqual(entry["name"], "SodaStream szódagép")
        self.assertEqual(entry["warranty_years"], 3)

        approved = client.get("/katalogus?status=approved")
        self.assertIn("SodaStream szódagép", approved.text)
        warranty_after = client.get("/reports/warranty?status=all")
        self.assertNotIn("Új cikkszám", warranty_after.text)

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    def test_warranty_rules_page(self) -> None:
        client, _auth = self.client()
        page = client.get("/reports/warranty/szabalyok")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Műszaki garancia – szabályrendszer", page.text)
        self.assertIn("Specifikus szabályok", page.text)
        self.assertIn("Általános szabályok", page.text)
        self.assertIn("Késélező", page.text)
        self.assertIn("Konyhai kés", page.text)
        self.assertIn("furesz", page.text)
        self.assertIn("csiszolo?pa", page.text)
        self.assertIn("pizsama", page.text)
        self.assertIn("Keresés a szabályok között", page.text)

        warranty = client.get("/reports/warranty")
        self.assertIn('href="/reports/warranty/szabalyok"', warranty.text)

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    def test_points_panels_from_snapshot(self) -> None:
        from lidl.points import SNAPSHOT_FILENAME, build_snapshot, save_snapshot

        snapshot = build_snapshot(
            {"availablePoints": 7209, "storeId": "HU0353", "rewards": []},
            [
                {
                    "id": "P1",
                    "date": "2026-07-02T10:00:00",
                    "totalAmount": 5000.0,
                    "store": {"id": "HU0353"},
                    "collectingModel": {
                        "points": 50,
                        "pointsDate": "2028-07-01T00:00:00Z",
                        "arePointsAvailable": True,
                    },
                }
            ],
        )
        save_snapshot(self.data_dir / SNAPSHOT_FILENAME, snapshot)
        client, _auth = self.client()

        dashboard = client.get("/").text
        self.assertIn("Lidl Pontok", dashboard)
        self.assertIn("7\u00a0209 pont", dashboard)

        reports = client.get("/reports").text
        self.assertIn("Lidl Pontok", reports)
        self.assertIn("Részletek", reports)

        detail = client.get("/reports/points").text
        self.assertIn("Érvényesség (FIFO szerint)", detail)
        self.assertIn("Havi gyűjtés", detail)
        self.assertNotIn("Jutalmak", detail)

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    def test_jobs_page_has_inline_log_toggle(self) -> None:
        payload = [
            {
                "id": "abc123abc123",
                "action": "fetch",
                "label": "Új nyugták letöltése",
                "source": "manual",
                "status": "done",
                "returncode": 0,
                "started_at": time.time() - 60,
                "finished_at": time.time() - 30,
                "log_name": "",
            }
        ]
        (self.data_dir / "jobs.json").write_text(json.dumps(payload), encoding="utf-8")
        manager = JobManager(
            self.data_dir, self.output_dir, settings_loader=lambda: self.settings
        )
        client = TestClient(
            create_app(self.store, manager, Auth(""), lambda: self.settings, None)
        )
        html = client.get("/jobs").text
        self.assertIn('data-log="abc123abc123"', html)
        self.assertIn('id="log-abc123abc123"', html)
        self.assertNotIn('target="_blank"', html)

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    def test_jpg_is_generated_on_demand(self) -> None:
        target = self.store.jpg_path(self.receipts[0])
        target.parent.mkdir(parents=True, exist_ok=True)

        def fake_render(*_args, **_kwargs):
            target.write_bytes(b"\xff\xd8\xff\xd9")

        with patch("lidl.web.data.render_receipts", side_effect=fake_render) as render:
            client, _auth = self.client()
            response = client.get(f"/receipts/{self.receipts[0]['id']}/jpg")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["content-type"], "image/jpeg")
            self.assertEqual(response.content, b"\xff\xd8\xff\xd9")
            render.assert_called_once()

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    def test_warranty_interpretation_can_be_edited(self) -> None:
        rows = self.store.warranty_rows()
        self.assertTrue(rows)
        row = rows[0]
        client, auth = self.client()
        response = client.post(
            f"/reports/warranty/{row['key']}/interpretation",
            data={
                "csrf": auth.csrf,
                "interpretation": "Kézi teszt értelmezés",
                "status": "all",
                "q": "",
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.store.invalidate_warranty()
        updated = {item["key"]: item for item in self.store.warranty_rows()}
        self.assertEqual(
            updated[row["key"]]["interpretation"], "Kézi teszt értelmezés"
        )
        self.assertTrue(updated[row["key"]]["manual"])

        response = client.post(
            f"/reports/warranty/{row['key']}/interpretation",
            data={
                "csrf": auth.csrf,
                "reset": "1",
                "status": "all",
                "q": "",
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.store.invalidate_warranty()
        reset = {item["key"]: item for item in self.store.warranty_rows()}
        self.assertEqual(
            reset[row["key"]]["interpretation"], row["auto_interpretation"]
        )
        self.assertFalse(reset[row["key"]]["manual"])

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    def test_csrf_and_invalid_action(self) -> None:
        client, auth = self.client()
        response = client.post("/jobs/start", data={"csrf": "bad", "action": "export"})
        self.assertEqual(response.status_code, 403)
        response = client.post(
            "/jobs/start",
            data={"csrf": auth.csrf, "action": "nope"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("kind=err", response.headers["location"])

    @unittest.skipIf(TestClient is None, "fastapi/httpx nincs telepítve")
    def test_password_protects_ui(self) -> None:
        client, auth = self.client("titok")
        response = client.get("/", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.headers["location"].startswith("/login"))
        response = client.post(
            "/login",
            data={"csrf": auth.csrf, "password": "rossz", "next": "/"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 401)
        response = client.post(
            "/login",
            data={"csrf": auth.csrf, "password": "titok", "next": "/"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.cookies.get(SESSION_COOKIE))
        response = client.get("/")
        self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()
