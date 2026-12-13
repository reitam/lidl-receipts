"""Webes felület a Lidl nyugták archívumhoz (FastAPI)."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import urllib.parse
import webbrowser
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Form, Query, Request, WebSocket
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import __version__, config
from ..auth import AuthError, TokenStore, refresh_access_token
from ..categories import FOOD
from ..catalog import (
    CATEGORY_OPTIONS,
    catalog_counts,
    category_options,
    matching_rows,
    valid_category,
    valid_food,
)
from ..jobs import ACTIONS, SYNC_ACTIONS, JobManager
from ..notify import send as send_notify
from ..receipt import receipt_datetime, receipt_total
from ..receipt import store_name as receipt_store_name
from ..scheduler import Scheduler, next_run_at
from ..shopping import SHOPPING_FILENAME, ShoppingList
from ..warranty import export_warranty_excel, load_overrides, rule_catalog, save_overrides
from .data import ReceiptStore, format_amount
from .live import (
    LIVE_COOKIE,
    LIVE_LOGIN_TTL,
    NOVNC_DIR,
    LiveError,
    LiveLoginManager,
    is_local_client,
    novnc_web_page,
)
from .loginflow import LoginFlowStore
from .security import SESSION_COOKIE, Auth

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

log = logging.getLogger(__name__)

PER_PAGE = 50
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _safe_next(value: str | None) -> str:
    target = str(value or "/")
    if not target.startswith("/") or target.startswith("//"):
        return "/"
    return target


def _num(value: float) -> str:
    return f"{float(value or 0):,.0f}".replace(",", "\u00a0")


def _dt(value, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if not value:
        return ""
    try:
        return value.strftime(fmt)
    except AttributeError:
        return str(value)


def create_app(
    store: ReceiptStore,
    manager: JobManager,
    auth: Auth,
    settings_loader=config.load_settings,
    flows: LoginFlowStore | None = None,
    live_manager: LiveLoginManager | None = None,
) -> FastAPI:
    if flows is None:
        flows = LoginFlowStore(TokenStore(config.token_path(store.country)))
    live = live_manager or LiveLoginManager(
        flows,
        store.data_dir,
        store.country,
        store.language,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        live.shutdown()

    app = FastAPI(
        title="Lidl nyugták",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    if NOVNC_DIR.is_dir():
        app.mount(
            "/auth/live/novnc",
            StaticFiles(directory=str(NOVNC_DIR)),
            name="novnc",
        )

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.filters["ft"] = format_amount
    templates.env.filters["num"] = _num
    templates.env.filters["dt"] = _dt
    templates.env.filters["ts"] = lambda value: (
        datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M") if value else ""
    )

    shopping = ShoppingList(store.data_dir / SHOPPING_FILENAME)

    static_mtimes = [
        int(path.stat().st_mtime)
        for path in (
            STATIC_DIR / "style.css",
            STATIC_DIR / "favicon.svg",
            STATIC_DIR / "favicon.ico",
            STATIC_DIR / "login-network.png",
        )
        if path.exists()
    ]
    static_version = str(max(static_mtimes, default=0))

    def context(request: Request, **extra) -> dict:
        settings = settings_loader()
        base = {
            "request": request,
            "version": __version__,
            "static_version": static_version,
            "auth_enabled": auth.enabled,
            "csrf": auth.csrf,
            "settings": settings,
            "country": store.country,
            "data_dir": store.data_dir,
            "output_dir": store.output_dir,
            "token_exists": store.token_exists(),
            "catalog_pending": store.catalog_pending_count(),
            "shopping_active": shopping.count_active(),
            "current_job": manager.current(),
            "next_run": next_run_at(settings),
            "active": "",
            "msg": request.query_params.get("msg", ""),
            "kind": request.query_params.get("kind", ""),
        }
        base.update(extra)
        return base

    def page(request: Request, name: str, status_code: int = 200, **extra) -> HTMLResponse:
        return templates.TemplateResponse(
            request, name, context(request, **extra), status_code=status_code
        )

    def flash(path: str, msg: str, kind: str = "ok", **params) -> RedirectResponse:
        query = {"msg": msg, "kind": kind}
        query.update({key: value for key, value in params.items() if value not in (None, "")})
        separator = "&" if "?" in path else "?"
        return RedirectResponse(f"{path}{separator}{urllib.parse.urlencode(query)}", status_code=303)

    def csrf_failed(request: Request) -> HTMLResponse:
        return page(
            request,
            "error.html",
            status_code=403,
            title="Érvénytelen kérés",
            message="A biztonsági token nem egyezik. Töltsd újra az oldalt, és próbáld újra.",
        )

    # -- auth ----------------------------------------------------------
    @app.middleware("http")
    async def auth_guard(request: Request, call_next):
        path = request.url.path
        public = (
            path.startswith("/static/")
            or path.startswith("/auth/live/novnc/")
            or path in ("/health", "/login", "/favicon.ico")
        )
        if public or not auth.enabled:
            return await call_next(request)
        if auth.valid(request.cookies.get(SESSION_COOKIE)):
            return await call_next(request)
        if path.endswith(".json") or path.startswith("/api/"):
            return JSONResponse({"error": "Bejelentkezés szükséges."}, status_code=401)
        target = _safe_next(request.url.path)
        if request.url.query:
            target = f"{target}?{request.url.query}"
        return RedirectResponse(
            f"/login?next={urllib.parse.quote(target, safe='')}", status_code=303
        )

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/"):
        if not auth.enabled:
            return RedirectResponse("/", status_code=303)
        return page(request, "login.html", next=_safe_next(next), active="login")

    @app.post("/login")
    def login_submit(
        request: Request,
        password: str = Form(""),
        next: str = Form("/"),
        csrf: str = Form(""),
    ):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        token = auth.login(password)
        if not token:
            return page(
                request,
                "login.html",
                status_code=401,
                next=_safe_next(next),
                active="login",
                error="Hibás jelszó.",
            )
        response = RedirectResponse(_safe_next(next), status_code=303)
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=7 * 24 * 3600,
            httponly=True,
            samesite="lax",
        )
        return response

    @app.post("/logout")
    def logout(request: Request, csrf: str = Form("")):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        auth.logout(request.cookies.get(SESSION_COOKIE))
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE)
        return response

    # -- Lidl bejelentkezés --------------------------------------------
    def _capability_for(request: Request) -> dict:
        capability = dict(live.capability())
        host = request.client.host if request.client else None
        if capability.get("mode") == "window" and not is_local_client(host):
            capability["available"] = False
            capability["reason"] = (
                "A helyi böngészős mód csak ugyanarról a gépről működik; "
                "használd a manuális bejelentkezést."
            )
        return capability

    def _live_session(request: Request):
        session = live.current()
        if session is None or not session.matches(
            request.cookies.get(LIVE_COOKIE)
        ):
            return None
        return session

    @app.get("/auth", response_class=HTMLResponse)
    def auth_page(request: Request):
        return page(
            request,
            "auth.html",
            flow=flows.current(),
            token_exists=store.token_exists(),
            active="auth",
        )

    @app.post("/auth/start")
    def auth_start(request: Request, csrf: str = Form("")):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        live.cancel_current()
        settings = settings_loader()
        flows.start(
            str(settings.get("country") or store.country),
            str(settings.get("language") or "hu"),
        )
        return RedirectResponse("/auth", status_code=303)

    @app.post("/auth/finish", response_class=HTMLResponse)
    def auth_finish(request: Request, pasted: str = Form(""), csrf: str = Form("")):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        if live.current_active():
            return flash(
                "/auth",
                "Előbb fejezd be a böngészős bejelentkezést, vagy szakítsd meg.",
                "err",
            )
        try:
            flows.finish(pasted)
        except AuthError as exc:
            return page(
                request,
                "auth.html",
                status_code=400,
                flow=flows.current(),
                token_exists=store.token_exists(),
                active="auth",
                live=_capability_for(request),
                live_session=None,
                error=str(exc),
                pasted=pasted,
            )
        return flash("/", "Sikeres bejelentkezés, a token elmentve.")

    @app.post("/auth/cancel")
    def auth_cancel(request: Request, csrf: str = Form("")):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        live.cancel_current()
        flows.cancel()
        return RedirectResponse("/auth", status_code=303)

    # -- böngészős (streamelt) bejelentkezés ----------------------------
    @app.post("/auth/live/start")
    def auth_live_start(request: Request, csrf: str = Form("")):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        capability = _capability_for(request)
        if not capability.get("available"):
            return flash(
                "/auth",
                capability.get("reason")
                or "A böngészős bejelentkezés nem elérhető.",
                "err",
            )
        settings = settings_loader()
        try:
            session = live.start(
                str(settings.get("country") or store.country),
                str(settings.get("language") or "hu"),
            )
        except LiveError as exc:
            return flash("/auth", str(exc), "err")
        response = RedirectResponse("/auth/live", status_code=303)
        response.set_cookie(
            LIVE_COOKIE,
            session.token,
            max_age=LIVE_LOGIN_TTL,
            httponly=True,
            samesite="lax",
            path="/auth/live",
            secure=request.url.scheme == "https",
        )
        return response

    @app.get("/auth/live", response_class=HTMLResponse)
    def auth_live_page(request: Request):
        session = _live_session(request)
        if session is None:
            return RedirectResponse("/auth", status_code=303)
        vnc_page = novnc_web_page()
        vnc_url = None
        if session.mode == "novnc" and vnc_page:
            vnc_url = (
                f"/auth/live/novnc/{vnc_page}"
                "?autoconnect=1&resize=scale&reconnect=0&path=%2Fauth%2Flive%2Fws"
            )
        return page(
            request,
            "auth_live.html",
            active="auth",
            live_session=session.snapshot(),
            live_mode=session.mode,
            vnc_url=vnc_url,
        )

    @app.get("/auth/live/status")
    def auth_live_status(request: Request):
        session = _live_session(request)
        if session is None:
            return JSONResponse(
                {"status": "missing", "message": "Nincs aktív bejelentkezés."},
                status_code=404,
            )
        return JSONResponse(session.snapshot())

    @app.post("/auth/live/advance")
    def auth_live_advance(request: Request, csrf: str = Form("")):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        session = _live_session(request)
        if session is not None:
            live.advance(session.token)
        return RedirectResponse("/auth/live", status_code=303)

    @app.post("/auth/live/type")
    async def auth_live_type(request: Request):
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "Hibás kérés."}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "Hibás kérés."}, status_code=400)
        if not auth.csrf_ok(str(payload.get("csrf") or "")):
            return JSONResponse(
                {"error": "Érvénytelen biztonsági token."}, status_code=403
            )
        session = _live_session(request)
        if session is None:
            return JSONResponse(
                {"error": "Nincs aktív bejelentkezés."}, status_code=404
            )
        text = str(payload.get("text") or "")
        if not text or len(text) > 4096:
            return JSONResponse(
                {"error": "Üres vagy túl hosszú szöveg."}, status_code=400
            )
        if not live.type_text(
            session.token, text, bool(payload.get("submit"))
        ):
            return JSONResponse(
                {"error": "A szöveget most nem lehet elküldeni."},
                status_code=409,
            )
        return JSONResponse({"ok": True})

    @app.post("/auth/live/cancel")
    def auth_live_cancel(request: Request, csrf: str = Form("")):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        session = _live_session(request)
        if session is not None:
            live.cancel(session.token)
        response = flash(
            "/auth", "A böngészős bejelentkezés megszakítva.", "info"
        )
        response.delete_cookie(LIVE_COOKIE, path="/auth/live")
        return response

    @app.post("/auth/live/reset")
    def auth_live_reset(request: Request, csrf: str = Form("")):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        live.reset_profile()
        response = flash(
            "/auth",
            "A böngésző profilja törölve. Indíts új bejelentkezést.",
            "info",
        )
        response.delete_cookie(LIVE_COOKIE, path="/auth/live")
        return response

    @app.websocket("/auth/live/ws")
    async def auth_live_ws(websocket: WebSocket):
        if auth.enabled and not auth.valid(
            websocket.cookies.get(SESSION_COOKIE)
        ):
            await websocket.close(code=4403)
            return
        port = live.websocket_port(websocket.cookies.get(LIVE_COOKIE))
        if port is None:
            await websocket.close(code=4404)
            return

        try:
            from websockets.asyncio.client import connect as ws_connect
        except ImportError:  # pragma: no cover - régebbi websockets
            from websockets import connect as ws_connect

        subprotocols = websocket.scope.get("subprotocols") or None
        upstream_kwargs: dict = {"max_size": None}
        if subprotocols:
            upstream_kwargs["subprotocols"] = subprotocols
        try:
            upstream = await ws_connect(
                f"ws://127.0.0.1:{port}/websockify",
                **upstream_kwargs,
            )
        except Exception:
            await websocket.close(code=1011)
            return

        await websocket.accept(
            subprotocol=(subprotocols[0] if subprotocols else None)
        )

        async def client_to_upstream() -> None:
            try:
                async for data in websocket.iter_bytes():
                    await upstream.send(data)
            except Exception:
                return

        async def upstream_to_client() -> None:
            try:
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)
            except Exception:
                return

        tasks = [
            asyncio.create_task(client_to_upstream()),
            asyncio.create_task(upstream_to_client()),
        ]
        try:
            _done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            try:
                await upstream.close()
            except Exception:
                pass

    @app.post("/auth/check")
    def auth_check(request: Request, csrf: str = Form("")):
        """A refresh token kipróbálása; siker esetén azonnal menti az újat."""
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        token_store = TokenStore(store.data_dir / f"token_{store.country}.json")
        token = token_store.load()
        if token is None:
            return flash("/auth", "Nincs mentett token – jelentkezz be.", "err")
        try:
            token = refresh_access_token(token)
            token_store.save(token)
        except AuthError as exc:
            return flash("/auth", f"A token nem használható: {exc}", "err")
        return flash("/auth", "A token érvényes, sikeresen frissítve.")

    # -- áttekintés ----------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, job: str = ""):
        stats = store.stats()
        recent = []
        for receipt in store.receipts[:6]:
            recent.append(
                {
                    "receipt": receipt,
                    "moment": receipt_datetime(receipt),
                    "total": receipt_total(receipt),
                    "store": receipt_store_name(receipt),
                    "pdf": store.pdf_path(receipt),
                    "item_count": len(store.items(receipt)),
                }
            )
        job_obj = manager.current() or (manager.get(job) if job else None)
        history = manager.history(50)
        last_sync = next(
            (
                item
                for item in history
                if item.action in SYNC_ACTIONS and item.status == "done"
            ),
            None,
        )
        return page(
            request,
            "dashboard.html",
            active="dashboard",
            stats=stats,
            recent=recent,
            points=store.points_snapshot(),
            job=job_obj,
            last_job=history[0] if history else None,
            last_sync=last_sync,
            actions=ACTIONS,
            now=datetime.now(),
        )

    # -- nyugták -------------------------------------------------------
    @app.get("/receipts", response_class=HTMLResponse)
    def receipts_page(
        request: Request,
        q: str = "",
        year: str = "",
        store_filter: str = Query("", alias="store"),
        page_no: str = "1",
    ):
        year_value = int(year) if str(year).isdigit() else None
        results = store.search(q, year_value, store_filter)
        total = len(results)
        pages = max(1, math.ceil(total / PER_PAGE))
        try:
            current = min(max(1, int(page_no)), pages)
        except (TypeError, ValueError):
            current = 1
        start = (current - 1) * PER_PAGE
        rows = []
        for receipt in results[start : start + PER_PAGE]:
            rows.append(
                {
                    "receipt": receipt,
                    "moment": receipt_datetime(receipt),
                    "total": receipt_total(receipt),
                    "store": receipt_store_name(receipt),
                    "item_count": len(store.items(receipt)),
                    "pdf": store.pdf_path(receipt),
                }
            )
        return page(
            request,
            "receipts.html",
            active="receipts",
            rows=rows,
            total=total,
            page=current,
            pages=pages,
            q=q,
            year=str(year_value or ""),
            store=store_filter,
            years=store.years(),
            stores=store.stores(),
        )

    @app.get("/receipts/{receipt_id}", response_class=HTMLResponse)
    def receipt_detail(request: Request, receipt_id: str):
        receipt = store.get(receipt_id)
        if receipt is None:
            return page(
                request,
                "error.html",
                status_code=404,
                title="Nincs ilyen nyugta",
                message=f"A(z) {receipt_id} azonosító nem található az archívumban.",
            )
        items = store.items(receipt)
        return page(
            request,
            "receipt.html",
            active="receipts",
            receipt=receipt,
            moment=receipt_datetime(receipt),
            total=receipt_total(receipt),
            store=receipt_store_name(receipt),
            items=items,
            pdf=store.pdf_path(receipt),
            jpg=store.jpg_path(receipt),
        )

    def _receipt_file(receipt_id: str, suffix: str):
        receipt = store.get(receipt_id)
        if receipt is None:
            return None
        path = store.pdf_path(receipt)
        if suffix == ".jpg":
            path = path.with_suffix(".jpg")
        return path if path.is_file() else None

    @app.get("/receipts/{receipt_id}/pdf")
    def receipt_pdf(receipt_id: str):
        path = _receipt_file(receipt_id, ".pdf")
        if path is None:
            return JSONResponse({"error": "A PDF még nem készült el."}, status_code=404)
        return FileResponse(path, media_type="application/pdf", filename=path.name)

    @app.get("/receipts/{receipt_id}/jpg")
    def receipt_jpg(receipt_id: str):
        receipt = store.get(receipt_id)
        if receipt is None:
            return JSONResponse({"error": "Nincs ilyen nyugta."}, status_code=404)
        try:
            path = store.ensure_jpg(receipt)
        except Exception:
            log.exception("JPG renderelési hiba: %s", receipt_id)
            return JSONResponse(
                {"error": "A JPG előállítása nem sikerült."}, status_code=500
            )
        if not path.is_file():
            return JSONResponse(
                {"error": "A JPG előállítása nem sikerült."}, status_code=500
            )
        return FileResponse(path, media_type="image/jpeg", filename=path.name)

    @app.get("/receipts/{receipt_id}/json")
    def receipt_json(receipt_id: str):
        receipt = store.get(receipt_id)
        if receipt is None:
            return JSONResponse({"error": "Nincs ilyen nyugta."}, status_code=404)
        path = store.data_dir / "receipts" / store.country / f"{receipt_id}.json"
        if not path.is_file():
            return JSONResponse({"error": "A nyers JSON nem található."}, status_code=404)
        return FileResponse(path, media_type="application/json", filename=path.name)

    @app.get("/receipts/{receipt_id}/preview", response_class=HTMLResponse)
    def receipt_preview(receipt_id: str):
        receipt = store.get(receipt_id)
        if receipt is None:
            return HTMLResponse("<p>Nincs ilyen nyugta.</p>", status_code=404)
        return HTMLResponse(store.preview_html(receipt))

    # -- tételek -------------------------------------------------------
    @app.get("/items", response_class=HTMLResponse)
    def items_page(
        request: Request,
        q: str = "",
        group: str = "year",
        page_number: int = Query(1, alias="page"),
    ):
        group = group if group in ("none", "year", "month") else "year"
        rows = store.search_items(q)
        # Szűrés nélkül ugyanazt a nyugta-szintű bontást használjuk, mint az
        # áttekintő, hogy a két nézet Food / Non Food számai egyezzenek.
        if q.strip():
            summary = store.item_summary(rows, group)
        else:
            summary = store.period_report(group)
        per_page = 100
        pages = max(1, math.ceil(len(rows) / per_page))
        page_number = max(1, min(page_number, pages))
        start = (page_number - 1) * per_page
        return page(
            request,
            "items.html",
            active="items",
            q=q,
            group=group,
            rows=rows[start : start + per_page],
            total_rows=len(rows),
            page=page_number,
            pages=pages,
            summary=summary,
        )

    # -- cikkszám-katalógus -------------------------------------------
    @app.get("/katalogus", response_class=HTMLResponse)
    def catalog_page(request: Request, status: str = "pending", q: str = ""):
        status = status if status in ("pending", "approved", "rejected", "all") else "pending"
        catalog = store.catalog()
        counts = catalog_counts(catalog)
        rows = matching_rows(catalog, status, q)
        matching_total = len(rows)
        if status == "approved" and len(rows) > 300:
            rows = rows[:300]
        settings = settings_loader()
        options = category_options(settings.get("catalog_categories", []))
        return page(
            request,
            "catalog.html",
            active="catalog",
            rows=rows,
            counts=counts,
            status=status,
            q=q,
            matching_total=matching_total,
            category_options=options,
        )

    @app.post("/katalogus/{article_id}")
    def catalog_update(
        request: Request,
        article_id: str,
        name: str = Form(""),
        food: str = Form(""),
        technical: str = Form(""),
        warranty_years: str = Form(""),
        category: str = Form(""),
        action: str = Form("save"),
        status_filter: str = Form("pending"),
        q: str = Form(""),
        csrf: str = Form(""),
    ):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        status_filter = (
            status_filter
            if status_filter in ("pending", "approved", "rejected", "all")
            else "pending"
        )
        catalog = store.catalog()
        entry = catalog.get("articles", {}).get(article_id)
        if not isinstance(entry, dict):
            return flash("/katalogus", "Ismeretlen cikkszám.", "err", status=status_filter, q=q)

        if action == "reject":
            store.update_catalog_entry(article_id, status="rejected", source="manual")
            return flash("/katalogus", "Cikkszám elutasítva.", "ok", status=status_filter, q=q)

        if action == "reset":
            store.update_catalog_entry(
                article_id,
                status="pending",
                approved_at="",
                source="manual",
            )
            return flash(
                "/katalogus",
                "Cikk visszaállítva jóváhagyásra.",
                "ok",
                status=status_filter,
                q=q,
            )

        food_value = valid_food(food or str(entry.get("food") or ""))
        technical_flag = bool(technical)
        settings = settings_loader()
        options = category_options(settings.get("catalog_categories", []))
        if food_value == FOOD:
            # Élelmiszernél nincs műszaki/garanciális besorolás.
            technical_flag = False
            years = 0
            category_value = ""
        else:
            years_raw = str(warranty_years or "").strip()
            if years_raw.isdigit():
                years = max(0, min(20, int(years_raw)))
            else:
                years = 3 if technical_flag else 0
            raw_category = str(category or "").strip()
            category_value = valid_category(raw_category, options)
            if raw_category and not category_value:
                return flash(
                    "/katalogus",
                    "Érvénytelen kategória.",
                    "err",
                    status=status_filter,
                    q=q,
                )

        fields = {
            "name": str(name or "").strip()[:120] or str(entry.get("name") or article_id),
            "food": food_value,
            "technical": technical_flag,
            "warranty_years": years,
            "category": category_value,
            "source": "manual",
        }
        if action == "approve":
            fields.update(
                {
                    "status": "approved",
                    "approved_at": datetime.now().date().isoformat(),
                    "confidence": "Biztos",
                }
            )
            message = "Cikkszám jóváhagyva."
        else:
            fields["status"] = str(entry.get("status") or "pending")
            message = "Cikkszám mentve."
        store.update_catalog_entry(article_id, **fields)
        return flash("/katalogus", message, "ok", status=status_filter, q=q)

    # -- bevásárlólista -----------------------------------------------
    @app.get("/bevasarlolista", response_class=HTMLResponse)
    def shopping_page(request: Request):
        return page(
            request,
            "shopping.html",
            active="shopping",
            items=shopping.active(),
            done_items=shopping.done(),
            active_count=shopping.count_active(),
            done_count=shopping.count_done(),
        )

    @app.post("/bevasarlolista/add")
    def shopping_add(
        request: Request,
        name: str = Form(""),
        note: str = Form(""),
        csrf: str = Form(""),
    ):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        try:
            shopping.add(name, note)
        except ValueError as exc:
            return flash("/bevasarlolista", str(exc), "err")
        return flash("/bevasarlolista", "Tétel hozzáadva.")

    @app.post("/bevasarlolista/{item_id}/edit")
    def shopping_edit(
        request: Request,
        item_id: str,
        name: str = Form(""),
        note: str = Form(""),
        csrf: str = Form(""),
    ):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        try:
            item = shopping.update(item_id, name, note)
        except ValueError as exc:
            return flash("/bevasarlolista", str(exc), "err")
        if item is None:
            return flash("/bevasarlolista", "Nincs ilyen tétel.", "err")
        return flash("/bevasarlolista", "Tétel módosítva.")

    @app.post("/bevasarlolista/{item_id}/toggle")
    def shopping_toggle(request: Request, item_id: str, csrf: str = Form("")):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        state = shopping.toggle(item_id)
        if state is None:
            return flash("/bevasarlolista", "Nincs ilyen tétel.", "err")
        if state:
            return flash("/bevasarlolista", "Megvéve.")
        return flash("/bevasarlolista", "Visszaállítva az aktív listára.")

    @app.post("/bevasarlolista/{item_id}/delete")
    def shopping_delete(request: Request, item_id: str, csrf: str = Form("")):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        if not shopping.delete(item_id):
            return flash("/bevasarlolista", "Nincs ilyen tétel.", "err")
        return flash("/bevasarlolista", "Tétel törölve.")

    @app.post("/bevasarlolista/clear-done")
    def shopping_clear_done(request: Request, csrf: str = Form("")):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        removed = shopping.clear_done()
        if not removed:
            return flash("/bevasarlolista", "Nincs megvásárolt tétel.", "info")
        return flash("/bevasarlolista", f"{removed} megvásárolt tétel törölve.")

    # -- kimutatások ---------------------------------------------------
    @app.get("/reports", response_class=HTMLResponse)
    def reports_page(request: Request):
        warranty = store.warranty_rows()
        active = [row for row in warranty if row["status"] == "Aktív"]
        files = store.report_paths()
        return page(
            request,
            "reports.html",
            active="reports",
            warranty_total=len(warranty),
            warranty_active=len(active),
            warranty_value=sum(row["price"] for row in active),
            warranty_expired=len(warranty) - len(active),
            files={key: path.is_file() for key, path in files.items()},
            stats=store.stats(),
            points=store.points_snapshot(),
            actions=ACTIONS,
        )

    @app.get("/reports/points", response_class=HTMLResponse)
    def points_page(request: Request):
        return page(
            request,
            "points.html",
            active="reports",
            points=store.points_snapshot(),
            actions=ACTIONS,
        )

    @app.get("/reports/warranty", response_class=HTMLResponse)
    def warranty_page(request: Request, status: str = "active", q: str = ""):
        rows = store.warranty_rows()
        needle = q.strip().casefold()
        filtered = []
        for row in rows:
            if status == "active" and row["status"] != "Aktív":
                continue
            if status == "expired" and row["status"] == "Aktív":
                continue
            if needle:
                haystack = " ".join(
                    str(row.get(key) or "")
                    for key in ("original", "interpretation", "article_id", "store", "category")
                ).casefold()
                if needle not in haystack:
                    continue
            filtered.append(row)
        return page(
            request,
            "warranty.html",
            active="reports",
            rows=filtered,
            total=len(rows),
            active_count=sum(1 for row in rows if row["status"] == "Aktív"),
            status=status if status in ("active", "expired", "all") else "all",
            q=q,
        )

    @app.get("/reports/warranty/szabalyok", response_class=HTMLResponse)
    def warranty_rules_page(request: Request):
        return page(
            request,
            "warranty_rules.html",
            active="reports",
            catalog=rule_catalog(),
        )

    @app.post("/reports/warranty/{key}/interpretation")
    def warranty_interpretation(
        request: Request,
        key: str,
        interpretation: str = Form(""),
        reset: str = Form(""),
        status: str = Form("all"),
        q: str = Form(""),
        csrf: str = Form(""),
    ):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        status = status if status in ("active", "expired", "all") else "all"
        valid_keys = {row["key"] for row in store.warranty_rows()}
        if key not in valid_keys:
            return flash(
                "/reports/warranty", "Ismeretlen tétel.", "err", status=status, q=q
            )

        overrides = load_overrides(store.warranty_overrides_path)
        if reset:
            overrides.pop(key, None)
            message = "Automatikus értelmezés visszaállítva."
        else:
            value = interpretation.strip()[:200]
            if value:
                overrides[key] = value
                message = "Értelmezés mentve."
            else:
                overrides.pop(key, None)
                message = "Automatikus értelmezés visszaállítva."
        save_overrides(store.warranty_overrides_path, overrides)
        store.invalidate_warranty()
        try:
            export_warranty_excel(
                store.warranty_rows(), store.report_paths()["warranty_xlsx"]
            )
        except Exception:
            log.exception("A garancia Excel újragenerálása nem sikerült.")
        return flash("/reports/warranty", message, "ok", status=status, q=q)

    # -- fájlletöltések ------------------------------------------------
    @app.get("/files/{kind}")
    def download(kind: str, request: Request):
        files = store.report_paths()
        if kind not in files:
            return JSONResponse({"error": "Ismeretlen fájl."}, status_code=404)
        path = files[kind]
        if not path.is_file():
            return JSONResponse({"error": "A fájl még nem készült el."}, status_code=404)
        media = "application/pdf" if path.suffix == ".pdf" else None
        return FileResponse(path, media_type=media, filename=path.name)

    # -- feladatok -----------------------------------------------------
    @app.post("/jobs/start")
    def job_start(
        request: Request,
        action: str = Form(""),
        csrf: str = Form(""),
    ):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        job, error = manager.start(action, source="manual")
        if job is None:
            return flash("/", error or "Nem sikerült elindítani.", "err")
        return flash("/", f"Elindult: {job.label}.", "ok", job=job.id)

    @app.post("/jobs/{job_id}/stop")
    def job_stop(request: Request, job_id: str, csrf: str = Form("")):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        if not manager.stop(job_id):
            return flash("/", "Ez a feladat már nem fut.", "err")
        return flash("/", "Leállítás kérve.", "ok", job=job_id)

    @app.get("/jobs/{job_id}.json")
    def job_state(job_id: str):
        job = manager.get(job_id)
        if job is None:
            return JSONResponse({"error": "Nincs ilyen feladat."}, status_code=404)
        return JSONResponse(job.to_dict())

    @app.get("/jobs/{job_id}/log", response_class=PlainTextResponse)
    def job_log(job_id: str):
        job = manager.get(job_id)
        if job is None:
            return PlainTextResponse("Nincs ilyen feladat.", status_code=404)
        return PlainTextResponse(manager.log_text(job))

    @app.get("/jobs", response_class=HTMLResponse)
    def jobs_page(request: Request):
        return page(
            request,
            "jobs.html",
            active="jobs",
            jobs=manager.history(40),
            actions=ACTIONS,
        )

    # -- beállítások ---------------------------------------------------
    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        cfg = settings_loader()
        return page(
            request,
            "settings.html",
            active="settings",
            cfg=cfg,
            base_categories=[value for value in CATEGORY_OPTIONS if value],
            custom_categories=cfg.get("catalog_categories", []),
            weekdays=config.WEEKDAY_NAMES,
            password_set=auth.enabled,
        )

    @app.post("/settings/schedule")
    def settings_schedule(
        request: Request,
        csrf: str = Form(""),
        schedule_enabled: str = Form(""),
        schedule_time: str = Form("19:00"),
        weekday: list[str] = Form(default=[]),
    ):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        if not TIME_RE.match(schedule_time.strip()):
            return flash("/settings", "Hibás időpont (ÓÓ:PP formátum kell).", "err")
        days = sorted(
            {int(value) for value in weekday if str(value).isdigit() and 0 <= int(value) <= 6}
        )
        settings = settings_loader()
        settings["schedule"] = {
            "enabled": schedule_enabled == "1",
            "time": schedule_time.strip(),
            "weekdays": days or [0, 1, 2, 3, 4, 5, 6],
        }
        config.save_settings(settings)
        return flash("/settings", "Az ütemezés mentve.")

    @app.post("/settings/ntfy")
    def settings_ntfy(
        request: Request,
        csrf: str = Form(""),
        ntfy_enabled: str = Form(""),
        ntfy_url: str = Form(""),
        ntfy_topic: str = Form(""),
        ntfy_token: str = Form(""),
        ntfy_on_manual: str = Form(""),
    ):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        settings = settings_loader()
        settings["ntfy"] = {
            "enabled": ntfy_enabled == "1",
            "url": ntfy_url.strip(),
            "topic": ntfy_topic.strip() or "lidl",
            "token": ntfy_token.strip(),
            "on_manual": ntfy_on_manual == "1",
        }
        config.save_settings(settings)
        return flash("/settings", "Az értesítés beállításai mentve.")

    @app.post("/settings/categories")
    def settings_categories(
        request: Request,
        csrf: str = Form(""),
        new_category: str = Form(""),
        remove_category: str = Form(""),
    ):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        settings = settings_loader()
        extras = [
            str(value).strip()
            for value in (settings.get("catalog_categories") or [])
            if str(value).strip()
        ]
        base = {value for value in CATEGORY_OPTIONS if value}
        if remove_category:
            if remove_category not in extras:
                return flash(
                    "/settings",
                    "Ez nem egyedi kategória, nem törölhető.",
                    "err",
                )
            extras = [value for value in extras if value != remove_category]
            message = "Kategória törölve."
        else:
            value = str(new_category or "").strip()[:40]
            if not value:
                return flash("/settings", "Add meg a kategória nevét.", "err")
            if value in base or value in extras:
                return flash("/settings", "Ez a kategória már létezik.", "err")
            extras.append(value)
            message = "Kategória hozzáadva."
        settings["catalog_categories"] = sorted(set(extras), key=str.casefold)
        config.save_settings(settings)
        return flash("/settings", message)

    @app.post("/settings/test-ntfy")
    def settings_test_ntfy(request: Request, csrf: str = Form("")):
        if not auth.csrf_ok(csrf):
            return csrf_failed(request)
        settings = settings_loader()
        ok = send_notify(
            settings,
            "Lidl: teszt",
            "Ez egy tesztértesítés a Lidl e-nyugta felületről.",
            tags=["white_check_mark"],
        )
        if ok:
            return flash("/settings", "A tesztértesítés elküldve.")
        return flash(
            "/settings",
            "Nem sikerült elküldeni (kapcsold be az ntfy-t, és ellenőrizd az URL-t/topicot).",
            "err",
        )

    # -- egyéb ---------------------------------------------------------
    @app.get("/health")
    def health():
        # A healthcheck ne építse fel a teljes tételindexet.
        stats = store.stats(food_split=False)
        running = manager.current()
        history = manager.history(20)
        latest = running or (history[0] if history else None)
        last_success = next(
            (job.finished_iso for job in history if job.status == "done"), ""
        )
        return {
            "status": "ok",
            "version": __version__,
            "country": store.country,
            "token": stats["token"],
            "receipts": stats["receipts"],
            "pdfs": stats["pdfs"],
            "last_job": latest.to_dict(False) if latest else None,
            "last_success": last_success,
        }

    @app.get("/favicon.ico")
    def favicon():
        path = STATIC_DIR / "favicon.ico"
        if not path.is_file():
            return PlainTextResponse("", status_code=204)
        return FileResponse(path, media_type="image/x-icon", filename="favicon.ico")

    return app


def _make_notifier(store: ReceiptStore, settings_loader):
    def notify(job) -> None:
        settings = settings_loader()
        cfg = settings.get("ntfy") or {}
        if not cfg.get("enabled"):
            return
        if job.status == "stopped":
            return
        is_error = job.status == "error"
        if job.source != "schedule" and not is_error and not cfg.get("on_manual"):
            return

        if is_error:
            token_markers = (
                "A Lidl elutasította a tokent",
                "Nincs mentett bejelentkezés",
                "refresh token",
                "HTTP 401",
            )
            token_problem = any(marker in job.output for marker in token_markers)
            if token_problem:
                title = "Lidl: bejelentkezés szükséges"
                message = (
                    "A token lejárt vagy visszavonták. Nyisd meg a felületet, "
                    "majd: Lidl fiók → Bejelentkezés indítása."
                )
                tags = ["key"]
            else:
                title = "Lidl: hiba a frissítésben"
                message = f"{job.label}: {job.status}. Nézd meg a naplót a felületen."
                tags = ["warning"]
            priority = "high"
        else:
            count, total = store.new_receipts_since(job.started_at)
            title = "Lidl: frissítés kész"
            parts = [f"{job.label}: kész ({job.duration})."]
            if count:
                parts.append(f"{count} új nyugta, {format_amount(total)}.")
            else:
                parts.append("Nincs új nyugta.")
            message = " ".join(parts)
            tags = ["shopping_cart"]
            priority = "default"
        send_notify(settings, title, message, tags=tags, priority=priority)

    return notify


def run_server(
    host: str = "0.0.0.0",
    port: int = 8101,
    open_browser: bool = False,
) -> None:
    import uvicorn

    config.ensure_dirs()
    settings = config.load_settings()
    store = ReceiptStore(
        config.DATA_DIR,
        config.OUTPUT_DIR,
        country=str(settings.get("country") or config.COUNTRY),
        language=str(settings.get("language") or config.LANGUAGE),
    )
    manager = JobManager(
        config.DATA_DIR,
        config.OUTPUT_DIR,
        settings_loader=config.load_settings,
        on_finish=None,
    )
    manager.on_finish = _make_notifier(store, config.load_settings)
    auth = Auth(config.UI_PASSWORD)
    flows = LoginFlowStore(TokenStore(config.token_path(store.country)))
    app = create_app(store, manager, auth, config.load_settings, flows)
    scheduler = Scheduler(manager, config.load_settings)
    scheduler.start()

    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{port}/"
    print(f"Lidl web: {url}")
    print(f"Adatok:   {config.DATA_DIR}")
    print(f"Kimenet:  {config.OUTPUT_DIR}")
    if auth.enabled:
        print("A felület jelszóval védett (LIDL_UI_PASSWORD).")
    if open_browser:
        import threading

        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    try:
        uvicorn.run(app, host=host, port=port, log_level="info")
    finally:
        scheduler.stop()
