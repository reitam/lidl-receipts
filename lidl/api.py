"""Lidl Plus nyugta API kliens (nem hivatalos, a mobilapp végpontjait utánozza)."""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Callable, Iterable

import requests

from .auth import AuthError, TokenData, TokenStore, refresh_access_token

TICKETS_BASE = "https://tickets.lidlplus.com/api"
HOME_BASE = "https://home.lidlplus.com/api/v2"
STORES_BASE = "https://stores.lidlplus.com/api/v4"
DEFAULT_APP_VERSION = "16.45.5"

Progress = Callable[[str], None]


class ApiError(RuntimeError):
    """Nyugta API hiba."""


class LidlClient:
    def __init__(
        self,
        store: TokenStore,
        app_version: str | None = None,
        timeout: float = 60,
        session: requests.Session | None = None,
    ):
        token = store.load()
        if token is None:
            raise AuthError("Nincs mentett bejelentkezés. Futtasd: python -m lidl login")
        self.store = store
        self.token: TokenData = token
        self.app_version = (
            app_version or os.environ.get("LIDL_APP_VERSION") or DEFAULT_APP_VERSION
        )
        self.timeout = timeout
        self.session = session or requests.Session()

    # ------------------------------------------------------------------ token

    def _ensure_access_token(self) -> str:
        if not self.token.access_valid:
            self.token = refresh_access_token(self.token)
            # A rotált refresh tokent azonnal mentjük, mielőtt bármi más történik.
            self.store.save(self.token)
        return self.token.access_token

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._ensure_access_token()}",
            "App-Version": self.app_version,
            "Operating-System": "iOs",
            "App": "com.lidl.eci.lidl.plus",
            "Accept-Language": self.token.language,
        }

    # --------------------------------------------------------------- requests

    def _request(self, url: str, params: dict | None = None, payload: dict | None = None) -> dict:
        refreshed = False
        last_error: Exception | None = None
        for attempt in range(1, 6):
            try:
                if payload is None:
                    response = self.session.get(
                        url, headers=self._headers(), params=params, timeout=self.timeout
                    )
                else:
                    response = self.session.post(
                        url, headers=self._headers(), params=params, json=payload,
                        timeout=self.timeout,
                    )
            except requests.RequestException as exc:
                last_error = exc
                self._sleep(attempt, f"hálózati hiba: {type(exc).__name__}")
                continue

            if response.status_code == 401 and not refreshed:
                self.token = refresh_access_token(self.token)
                self.store.save(self.token)
                refreshed = True
                continue

            if response.status_code in (429, 500, 502, 503, 504):
                last_error = ApiError(f"HTTP {response.status_code}")
                retry_after = response.headers.get("Retry-After")
                wait = float(retry_after) if retry_after and retry_after.isdigit() else None
                self._sleep(attempt, f"HTTP {response.status_code}", wait)
                continue

            if response.status_code == 426:
                raise ApiError(
                    "A Lidl szerver elutasította az App-Version fejlécet. "
                    "Próbáld frissíteni: set LIDL_APP_VERSION=17.0.0"
                )

            try:
                response.raise_for_status()
            except requests.HTTPError as exc:
                raise ApiError(
                    f"Nyugta API hiba (HTTP {response.status_code}): {response.text[:300]}"
                ) from exc

            try:
                return response.json()
            except ValueError as exc:
                raise ApiError("A Lidl szerver nem JSON-t adott vissza.") from exc

        raise ApiError(f"Sikertelen kérés többszöri próbálkozás után: {last_error}")

    @staticmethod
    def _sleep(attempt: int, reason: str, override: float | None = None) -> None:
        delay = override if override is not None else min(2 ** (attempt - 1), 30)
        print(f"  {reason}; újrapróbálkozás {delay:.0f} mp múlva...")
        time.sleep(delay)

    # ---------------------------------------------------------------- receipts

    def list_tickets(self) -> list[dict]:
        """Az összes nyugta összefoglalója, legújabbtól a legrégebbi felé."""
        url = f"{TICKETS_BASE}/v2/{self.token.country}/tickets"
        first = self._request(url, params={"pageNumber": 1, "onlyFavorite": "false"})
        tickets: list[dict] = list(first.get("tickets") or [])
        size = int(first.get("size") or len(tickets) or 25)
        total = int(first.get("totalCount") or len(tickets))
        pages = max(1, math.ceil(total / size))

        for page in range(2, pages + 1):
            data = self._request(url, params={"pageNumber": page, "onlyFavorite": "false"})
            batch = data.get("tickets") or []
            if not batch:
                break
            tickets.extend(batch)

        # Biztonsági deduplikáció.
        seen: set[str] = set()
        unique: list[dict] = []
        for ticket in tickets:
            ticket_id = str(ticket.get("id") or "")
            if ticket_id and ticket_id not in seen:
                seen.add(ticket_id)
                unique.append(ticket)
        return unique

    def ticket(self, ticket_id: str) -> dict:
        url = f"{TICKETS_BASE}/v3/{self.token.country}/tickets/{ticket_id}"
        return self._request(url)

    # ------------------------------------------------------------------ points

    def points(self, store_id: str | None = None) -> dict:
        """Lidl Pontok egyenleg és jutalom-katalógus.

        A Lidl kezdőképernyő ``collectingModel`` modulját kéri le. A modulhoz
        kötelező egy bolt-azonosító (``storeId``, pl. ``HU0353``), a pontok
        viszont fiók-szintűek, ezért bármelyik bolt kódja megfelel.
        """
        store = (store_id or "").strip() or self.default_store_id()
        payload = {
            "storeId": store,
            "modules": [{"moduleName": "collectingModel", "aggregateVersion": 1}],
        }
        data = self._request(f"{HOME_BASE}/{self.token.country}/home/logged", payload=payload)
        model = data.get("collectingModel") if isinstance(data, dict) else None
        if not isinstance(model, dict) or "availablePoints" not in model:
            raise ApiError(
                "A Lidl nem adott pont-adatot (collectingModel). Lehet, hogy a "
                "fiókban még nincs Lidl Pontok, vagy a modul neve megváltozott."
            )
        model.setdefault("storeId", store)
        return model

    def default_store_id(self) -> str:
        """Egy bolt-azonosító a pont-modulhoz (az első találat)."""
        stores = self._request(f"{STORES_BASE}/{self.token.country}")
        items = stores if isinstance(stores, list) else (stores.get("stores") or [])
        for store in items:
            code = str(store.get("storeKey") or store.get("id") or "").strip()
            if code:
                return code
        raise ApiError("Nem találtam bolt-azonosítót a Lidl bolt-listájában.")


def safe_id(ticket_id: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in str(ticket_id))


def fetch_all(
    client: LidlClient,
    receipts_dir: Path,
    force: bool = False,
    limit: int | None = None,
    delay: float = 0.25,
    progress: Progress | None = None,
) -> dict:
    """Letölti az összes nyugta részletes JSON-ját egyenként, inkrementálisan."""
    say = progress or (lambda message: print(message))
    receipts_dir.mkdir(parents=True, exist_ok=True)

    tickets = client.list_tickets()
    api_total = len(tickets)
    if limit:
        tickets = tickets[:limit]
    say(f"Összesen {api_total} nyugta az API szerint; most {len(tickets)} kerül feldolgozásra.")

    downloaded = 0
    skipped = 0
    errors: list[tuple[str, str]] = []
    new_ids: list[str] = []

    for index, summary in enumerate(tickets, 1):
        ticket_id = str(summary.get("id") or "")
        if not ticket_id:
            continue
        path = receipts_dir / f"{safe_id(ticket_id)}.json"
        if path.exists() and not force:
            skipped += 1
            continue
        try:
            detail = client.ticket(ticket_id)
            if not detail.get("id"):
                detail["id"] = ticket_id
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(detail, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
            downloaded += 1
            new_ids.append(ticket_id)
        except Exception as exc:  # egy hibás nyugta ne állítsa meg az egészet
            errors.append((ticket_id, str(exc)))
        if index % 10 == 0 or index == len(tickets):
            say(f"  {index}/{len(tickets)} (letöltve: {downloaded}, kihagyva: {skipped})")
        if delay:
            time.sleep(delay)

    return {
        "total": len(tickets),
        "downloaded": downloaded,
        "skipped": skipped,
        "errors": errors,
        "new_ids": new_ids,
    }


def refresh_pending_points(
    client: LidlClient,
    receipts_dir: Path,
    *,
    now=None,
    delay: float = 0.25,
    progress: Progress | None = None,
) -> dict:
    """Az esedékes, még függő pontú nyugták újraletöltése.

    A vásárlás napján letöltött nyugta JSON a pontokat még függőben
    (``arePointsAvailable: false``) tartalmazza a másnapi jóváírás
    dátumával. Ha a jóváírás napja eljött, a részletes nyugta újrakérése
    már a jóváírt állapotot és a valódi lejárati dátumot adja vissza.
    """
    from .points import pending_credit_due

    say = progress or (lambda _message: None)
    root = Path(receipts_dir)
    checked = 0
    refreshed = 0
    errors: list[tuple[str, str]] = []
    updated_ids: list[str] = []
    if not root.is_dir():
        return {"checked": 0, "refreshed": 0, "errors": [], "updated_ids": []}

    for path in sorted(root.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if not pending_credit_due(data.get("collectingModel"), now):
            continue
        ticket_id = str(data.get("id") or path.stem)
        checked += 1
        try:
            detail = client.ticket(ticket_id)
        except AuthError:
            raise
        except Exception as exc:  # egy hibás nyugta ne állítsa meg az egészet
            errors.append((ticket_id, str(exc)))
            say(f"  {ticket_id}: pont-frissítés hiba: {str(exc)[:100]}")
            continue
        model = detail.get("collectingModel") if isinstance(detail, dict) else None
        if not isinstance(model, dict) or not model.get("arePointsAvailable"):
            # Az API még mindig függőben látja (pl. épp most fordult a nap).
            continue
        if not detail.get("id"):
            detail["id"] = ticket_id
        tmp = path.with_suffix(".json.tmp")
        try:
            tmp.write_text(
                json.dumps(detail, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            os.replace(tmp, path)
        except OSError as exc:
            errors.append((ticket_id, str(exc)))
            continue
        refreshed += 1
        updated_ids.append(ticket_id)
        say(f"  {ticket_id}: pont jóváírva ({model.get('points')} pont)")
        if delay:
            time.sleep(delay)

    return {
        "checked": checked,
        "refreshed": refreshed,
        "errors": errors,
        "updated_ids": updated_ids,
    }


def iter_receipt_files(receipts_dir: Path) -> Iterable[Path]:
    return sorted(Path(receipts_dir).glob("*.json"))
