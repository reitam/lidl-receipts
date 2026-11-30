"""Szerveroldali, streamelt böngészős Lidl-bejelentkezés.

A Lidl OAuth csak a ``com.lidlplus.app://callback`` címre irányít vissza,
ezért a callbacket annak a böngészőnek kell elkapnia, amelyik a loginot
végzi. Itt ezt a böngészőt az alkalmazás indítja:

* Linuxon (Dockerben) Xvfb + x11vnc + websockify + noVNC segítségével a
  böngésző a szerveren fut, és a webes felületen keresztül vezérelhető.
* Windowson/macOS-en helyi ablakban nyílik meg (ha az app ugyanazon a
  gépen fut).

A felhasználó először a lidl.hu-ra lép be (e-mail/jelszó vagy Google),
majd a felület "Tovább" gombjára az app megnyitja a Lidl Plus natív
kliens authorize URL-jét. Az SSO session miatt ez már visszairányít a
callbackre; a Playwright/CDP elkapja, a szerver tokencserét végez, és
elmenti a tokent. A böngésző profilja az adatmappában marad, így a
lidl.hu-s session később is használható.
"""

from __future__ import annotations

import logging
import os
import queue
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..auth import (
    AuthError,
    TokenStore,
    _find_browser,
    exchange_code,
    extract_code,
    extract_state,
)
from .loginflow import FLOW_TTL, LoginFlow, LoginFlowStore

log = logging.getLogger(__name__)

LIVE_LOGIN_TTL = FLOW_TTL
LIVE_COOKIE = "lidl_live_login"
LIDL_HU_LOGIN = "https://www.lidl.hu/user-api/login?step=login&redirect=/"
NOVNC_DIR = Path(os.environ.get("LIDL_NOVNC_DIR", "/usr/share/novnc"))
PROFILE_DIRNAME = "login-browser-profile"

ACTIVE_STATUSES = {"starting", "waiting_login", "waiting_callback"}
TERMINAL_STATUSES = {"success", "error", "cancelled", "expired"}

STATUS_LABELS = {
    "starting": "Böngésző indítása…",
    "waiting_login": "Jelentkezz be a lidl.hu-ra",
    "waiting_callback": "Várunk a Lidl visszairányítására…",
    "success": "Sikeres bejelentkezés",
    "error": "Hiba",
    "cancelled": "Megszakítva",
    "expired": "Lejárt",
}


class LiveError(RuntimeError):
    """A böngészős bejelentkezés nem indítható vagy megszakadt."""


def _which(name: str) -> str | None:
    return shutil.which(name)


def novnc_web_page() -> str | None:
    """A noVNC statikus kliens HTML-je, ha telepítve van."""
    for name in ("vnc.html", "vnc_lite.html"):
        if (NOVNC_DIR / name).is_file():
            return name
    return None


def live_capability() -> dict[str, Any]:
    """A böngészős bejelentkezés elérhetősége ezen a telepítésen."""
    enabled = os.environ.get("LIDL_LIVE_LOGIN", "0").strip().lower()
    if enabled in ("0", "false", "no", "off"):
        return {
            "available": False,
            "mode": "",
            "reason": "A böngészős bejelentkezés ki van kapcsolva (LIDL_LIVE_LOGIN=0).",
        }

    if sys.platform.startswith("linux"):
        missing = [
            name
            for name in ("Xvfb", "x11vnc", "websockify")
            if not _which(name)
        ]
        if novnc_web_page() is None:
            missing.append(str(NOVNC_DIR))
        if missing:
            return {
                "available": False,
                "mode": "novnc",
                "reason": "Hiányzó csomagok: " + ", ".join(missing),
            }
        return {"available": True, "mode": "novnc", "reason": ""}

    if sys.platform in ("win32", "darwin"):
        if _find_browser() is None:
            return {
                "available": False,
                "mode": "window",
                "reason": "Nem található Chrome vagy Edge a helyi böngészős módhoz.",
            }
        return {"available": True, "mode": "window", "reason": ""}

    return {
        "available": False,
        "mode": "",
        "reason": "Ezen a platformon nincs böngészős bejelentkezés.",
    }


def is_local_client(host: str | None) -> bool:
    return host in ("127.0.0.1", "::1", "localhost", "testclient")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _free_display() -> int:
    for number in range(99, 130):
        if not Path(f"/tmp/.X{number}-lock").exists() and not Path(
            f"/tmp/.X11-unix/X{number}"
        ).exists():
            return number
    raise LiveError("Nincs szabad virtuális X display a böngészőhöz.")


def _wait_port(port: int, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def _wait_file(path: Path, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists():
            return True
        time.sleep(0.1)
    return False


def _akamai_blocked(page) -> bool:
    """A Lidl Akamai WAF „Access Denied” oldala."""
    try:
        url = str(getattr(page, "url", "") or "")
        if "errors.edgesuite.net" in url:
            return True
        title = str(page.title() or "")
        if "access denied" in title.casefold():
            return True
    except Exception:
        pass
    return False


def _terminate(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        else:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
    except OSError:
        try:
            process.terminate()
        except OSError:
            pass
    try:
        process.wait(timeout=5)
    except Exception:
        try:
            process.kill()
        except OSError:
            pass


def _popen_kwargs() -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
    else:  # pragma: no cover - Windows
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    return kwargs


@dataclass
class LiveSession:
    token: str
    flow: LoginFlow
    mode: str
    created_at: float = field(default_factory=time.time)
    status: str = "starting"
    message: str = ""
    ws_ready: bool = False
    display: str = ""
    rfb_port: int = 0
    ws_port: int = 0
    thread: threading.Thread | None = None
    processes: list[subprocess.Popen] = field(default_factory=list)
    advance_event: threading.Event = field(default_factory=threading.Event)
    stop_event: threading.Event = field(default_factory=threading.Event)
    input_queue: queue.Queue[tuple[str, bool]] = field(
        default_factory=lambda: queue.Queue(maxsize=8)
    )
    lock: threading.RLock = field(default_factory=threading.RLock)

    def matches(self, token: str | None) -> bool:
        return bool(token) and secrets.compare_digest(self.token, str(token))

    def set_status(self, status: str, message: str = "") -> None:
        with self.lock:
            self.status = status
            self.message = message

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            status = self.status
            ready = (
                self.ws_ready
                if self.mode == "novnc"
                else status in ("waiting_login", "waiting_callback")
            )
            return {
                "status": status,
                "label": STATUS_LABELS.get(status, status),
                "message": self.message,
                "mode": self.mode,
                "ready": ready,
                "can_advance": status in ("waiting_login", "waiting_callback"),
                "expires_in": max(
                    0, int(self.created_at + LIVE_LOGIN_TTL - time.time())
                ),
            }


class LiveLoginManager:
    """Egyszerre egy böngészős bejelentkezési sessiont kezel."""

    def __init__(
        self,
        flows: LoginFlowStore,
        data_dir: Path,
        country: str = "HU",
        language: str = "hu",
        capability: dict[str, Any] | None = None,
    ):
        self.flows = flows
        self.data_dir = Path(data_dir).resolve()
        self.country = country.upper()
        self.language = language.lower()
        self._capability = capability or live_capability()
        self._lock = threading.RLock()
        self._session: LiveSession | None = None

    # -- publikus API --------------------------------------------------
    def capability(self) -> dict[str, Any]:
        return dict(self._capability)

    def current(self) -> LiveSession | None:
        with self._lock:
            return self._session

    def current_active(self) -> LiveSession | None:
        with self._lock:
            session = self._session
            if session and session.status in ACTIVE_STATUSES:
                return session
            return None

    def start(
        self, country: str | None = None, language: str | None = None
    ) -> LiveSession:
        if not self._capability.get("available"):
            raise LiveError(
                self._capability.get("reason")
                or "A böngészős bejelentkezés nem elérhető."
            )
        with self._lock:
            previous = self._session
            if previous and previous.status in ACTIVE_STATUSES:
                self._stop_session(previous)
            flow = self.flows.start(
                (country or self.country).upper(),
                (language or self.language).lower(),
            )
            session = LiveSession(
                token=secrets.token_urlsafe(32),
                flow=flow,
                mode=str(self._capability.get("mode") or ""),
            )
            self._session = session
            session.thread = threading.Thread(
                target=self._run,
                args=(session,),
                name="lidl-live-login",
                daemon=True,
            )
            session.thread.start()
            return session

    def advance(self, token: str | None) -> bool:
        session = self._valid_session(token)
        if session is None:
            return False
        session.advance_event.set()
        return True

    def type_text(
        self, token: str | None, text: str, submit: bool = False
    ) -> bool:
        """A távoli böngésző fókuszált mezőjébe illeszti a szöveget."""
        text = str(text or "")
        if not text or len(text) > 4096:
            return False
        session = self._valid_session(token)
        if session is None:
            return False
        try:
            session.input_queue.put_nowait((text, bool(submit)))
        except queue.Full:
            return False
        return True

    def cancel(self, token: str | None) -> bool:
        session = self._valid_session(token)
        if session is None:
            return False
        session.set_status("cancelled", "Bejelentkezés megszakítva.")
        session.stop_event.set()
        return True

    def cancel_current(self) -> None:
        with self._lock:
            session = self._session
        if session and session.status in ACTIVE_STATUSES:
            self.cancel(session.token)

    def reset_profile(self) -> None:
        """Leállítja az aktív sessiont és törli a böngésző profilját."""
        with self._lock:
            session = self._session
        if session is not None:
            session.stop_event.set()
            if session.thread and session.thread.is_alive():
                session.thread.join(timeout=10)
            for process in list(session.processes):
                _terminate(process)
        shutil.rmtree(self.data_dir / PROFILE_DIRNAME, ignore_errors=True)

    def websocket_port(self, token: str | None) -> int | None:
        session = self._valid_session(token)
        if session is None or session.mode != "novnc" or not session.ws_ready:
            return None
        return session.ws_port

    def shutdown(self) -> None:
        with self._lock:
            session = self._session
        if session:
            session.stop_event.set()
            if session.thread and session.thread.is_alive():
                session.thread.join(timeout=10)
            for process in list(session.processes):
                _terminate(process)

    # -- belső ---------------------------------------------------------
    def _valid_session(self, token: str | None) -> LiveSession | None:
        with self._lock:
            session = self._session
            if session is None or not session.matches(token):
                return None
            if session.status not in ACTIVE_STATUSES:
                return None
            if session.created_at + LIVE_LOGIN_TTL <= time.time():
                session.set_status("expired", "Lejárt a bejelentkezési idő.")
                session.stop_event.set()
                return None
            return session

    def _stop_session(self, session: LiveSession) -> None:
        session.stop_event.set()
        if session.thread and session.thread.is_alive():
            session.thread.join(timeout=10)
        if session.thread and session.thread.is_alive():
            for process in list(session.processes):
                _terminate(process)

    def _run(self, session: LiveSession) -> None:
        playwright = None
        browser = None
        try:
            if session.mode == "novnc":
                self._start_display(session)
            session.set_status("starting", "Böngésző indítása…")

            from playwright.sync_api import sync_playwright

            playwright = sync_playwright().start()
            browser, context, page = self._open_browser(playwright, session)
            session.set_status(
                "waiting_login",
                "Jelentkezz be a lidl.hu-ra a böngészőben, majd kattints a Tovább gombra.",
            )

            captured: list[str] = []

            def on_request(request) -> None:
                if request.url.startswith("com.lidlplus.app://callback"):
                    captured.append(request.url)

            context.on("request", on_request)

            try:
                page.goto(
                    LIDL_HU_LOGIN,
                    wait_until="domcontentloaded",
                    timeout=60000,
                )
            except Exception as exc:  # a felhasználó kézzel is navigálhat
                log.warning("A lidl.hu megnyitása nem sikerült: %s", exc)

            if _akamai_blocked(page):
                session.set_status(
                    "error",
                    "A Lidl átmenetileg blokkolta a böngészőt (Access Denied). "
                    "Nyisd le a „Profil törlése” részt, töröld a böngésző "
                    "profilját, és indíts új bejelentkezést.",
                )
                return

            advanced = False
            last_block_check = 0.0
            while not session.stop_event.is_set():
                if session.created_at + LIVE_LOGIN_TTL <= time.time():
                    session.set_status("expired", "Lejárt a bejelentkezési idő.")
                    break
                if not advanced and session.advance_event.is_set():
                    advanced = True
                    session.set_status("waiting_callback", "Várunk a Lidl visszairányítására…")
                    try:
                        page.goto(session.flow.url, wait_until="commit", timeout=60000)
                    except Exception as exc:
                        log.warning("A Lidl Plus authorize URL nem töltődött be: %s", exc)
                try:
                    page.wait_for_timeout(250)
                except Exception:
                    session.set_status("error", "A böngészőablak bezáródott.")
                    break
                self._drain_inputs(session, context)
                if time.time() - last_block_check > 2:
                    last_block_check = time.time()
                    if _akamai_blocked(page):
                        session.set_status(
                            "error",
                            "A Lidl átmenetileg blokkolta a böngészőt "
                            "(Access Denied). Töröld a böngésző profilját, "
                            "és indíts új bejelentkezést.",
                        )
                        break
                if captured:
                    self._finish(session, captured[0])
                    break
            else:
                if session.status not in TERMINAL_STATUSES:
                    session.set_status("cancelled", "Bejelentkezés megszakítva.")
        except LiveError as exc:
            session.set_status("error", str(exc))
        except AuthError as exc:
            session.set_status("error", str(exc)[:300])
        except Exception as exc:  # pragma: no cover - váratlan környezeti hiba
            log.exception("Böngészős bejelentkezési hiba")
            session.set_status("error", f"Váratlan hiba: {str(exc)[:240]}")
        finally:
            self._cleanup(session, browser, playwright)

    def _drain_inputs(self, session: LiveSession, context) -> None:
        while True:
            try:
                text, submit = session.input_queue.get_nowait()
            except queue.Empty:
                break
            try:
                pages = list(getattr(context, "pages", []) or [])
                target = pages[-1] if pages else None
                if target is None:
                    continue
                target.bring_to_front()
                target.keyboard.insert_text(text)
                if submit:
                    target.keyboard.press("Enter")
            except Exception:
                log.warning("A böngészőbe küldött szöveget nem sikerült beilleszteni.")

    def _finish(self, session: LiveSession, callback_url: str) -> None:
        state = extract_state(callback_url)
        if state is not None and state != session.flow.state:
            session.set_status(
                "error",
                "A visszairányítási state nem egyezik. Indíts új bejelentkezést.",
            )
            return
        try:
            code = extract_code(callback_url)
            token = exchange_code(
                code,
                session.flow.verifier,
                session.flow.country,
                session.flow.language,
            )
            self.flows.store.save(token)
            self.flows.cancel()
            session.set_status(
                "success", "Sikeres bejelentkezés, a token elmentve."
            )
            log.info("Böngészős bejelentkezés sikeres.")
        except Exception as exc:
            log.warning("A callback feldolgozása nem sikerült: %s", exc)
            session.set_status("error", f"A bejelentkezés nem sikerült: {str(exc)[:240]}")

    # -- böngésző ------------------------------------------------------
    def _profile_dir(self) -> Path:
        path = self.data_dir / PROFILE_DIRNAME
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
        for name in (
            "SingletonLock",
            "SingletonCookie",
            "SingletonSocket",
            "DevToolsActivePort",
        ):
            try:
                (path / name).unlink()
            except OSError:
                pass
        return path

    def _browser_executable(self, playwright) -> str:
        if sys.platform == "win32":
            found = _find_browser()
            if found:
                return found[1]
        elif sys.platform == "darwin":
            for candidate in (
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
            ):
                if Path(candidate).is_file():
                    return candidate
        else:
            # Linuxon a Google Chrome stable a legjobb (a Lidl Akamai védelme
            # a Chromium/„Chrome for Testing” ujjlenyomatot könnyebben
            # blokkolja); ha nincs, a Chromium is megfelel.
            for name in (
                "google-chrome-stable",
                "google-chrome",
                "chromium",
                "chromium-browser",
            ):
                found = _which(name)
                if found:
                    return found
        try:
            path = playwright.chromium.executable_path
            if Path(path).is_file():
                return str(path)
        except Exception:
            pass
        for name in (
            "google-chrome-stable",
            "google-chrome",
            "chromium",
            "chromium-browser",
        ):
            found = _which(name)
            if found:
                return found
        raise LiveError("Nem található Chrome, Edge vagy Chromium a bejelentkezéshez.")

    def _open_browser(self, playwright, session: LiveSession):
        profile = self._profile_dir()
        env = os.environ.copy()
        if session.display:
            env["DISPLAY"] = session.display

        try:
            process, browser = self._open_browser_cdp(playwright, session, profile, env)
        except Exception as exc:
            log.warning("Közvetlen böngészőindítás nem sikerült (%s), Playwright indítás.", exc)
            browser, context = self._open_browser_playwright(playwright, session, profile, env)
            page = context.pages[0] if context.pages else context.new_page()
            return browser, context, page
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.pages[0] if context.pages else context.new_page()
        return browser, context, page

    def _open_browser_cdp(self, playwright, session: LiveSession, profile: Path, env: dict):
        executable = self._browser_executable(playwright)
        args = [
            executable,
            f"--user-data-dir={profile}",
            "--remote-debugging-port=0",
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-session-crashed-bubble",
            "--window-size=1280,920",
            "--window-position=0,0",
            "about:blank",
        ]
        if sys.platform.startswith("linux"):
            args[1:1] = [
                "--no-sandbox",
                "--test-type",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--password-store=basic",
            ]
        process = subprocess.Popen(args, env=env, **_popen_kwargs())
        session.processes.append(process)
        port_file = profile / "DevToolsActivePort"
        if not _wait_file(port_file, timeout=15):
            _terminate(process)
            raise LiveError("A böngésző nem indult el (nincs debug port).")
        try:
            port = int(port_file.read_text(encoding="utf-8").splitlines()[0])
        except (OSError, ValueError, IndexError) as exc:
            _terminate(process)
            raise LiveError("A böngésző debug portja nem olvasható.") from exc
        browser = None
        for attempt in range(20):
            try:
                browser = playwright.chromium.connect_over_cdp(
                    f"http://127.0.0.1:{port}", timeout=5000
                )
                break
            except Exception:
                if attempt == 19:
                    _terminate(process)
                    raise
                time.sleep(0.25)
        return process, browser

    def _open_browser_playwright(self, playwright, session: LiveSession, profile: Path, env: dict):
        base_args = [
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-session-crashed-bubble",
            "--window-size=1280,920",
        ]
        if sys.platform.startswith("linux"):
            base_args += [
                "--no-sandbox",
                "--test-type",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--password-store=basic",
            ]
        options: list[dict[str, Any]] = [{}]
        if sys.platform == "win32":
            options = [{"channel": "chrome"}, {"channel": "msedge"}, {}]
        last_error: Exception | None = None
        for extra in options:
            kwargs: dict[str, Any] = {
                "user_data_dir": str(profile),
                "headless": False,
                "args": base_args,
                "env": env,
                "viewport": None,
            }
            kwargs.update(extra)
            try:
                context = playwright.chromium.launch_persistent_context(**kwargs)
                return context.browser, context
            except Exception as exc:
                last_error = exc
        raise LiveError(f"A böngésző nem indítható: {last_error}")

    def _cleanup(self, session: LiveSession, browser, playwright) -> None:
        with session.lock:
            session.ws_ready = False
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass
        for process in reversed(list(session.processes)):
            _terminate(process)
        session.processes.clear()

    # -- virtuális display + noVNC --------------------------------------
    def _start_display(self, session: LiveSession) -> None:
        number = _free_display()
        display = f":{number}"
        xvfb = subprocess.Popen(
            [
                "Xvfb",
                display,
                "-screen",
                "0",
                "1280x960x24",
                "-nolisten",
                "tcp",
                "-ac",
            ],
            **_popen_kwargs(),
        )
        session.processes.append(xvfb)
        session.display = display
        if not _wait_file(Path(f"/tmp/.X11-unix/X{number}"), timeout=10):
            raise LiveError("A virtuális X display nem indult el.")
        env = {**os.environ, "DISPLAY": display}

        if _which("openbox"):
            try:
                wm = subprocess.Popen(["openbox"], env=env, **_popen_kwargs())
                session.processes.append(wm)
            except OSError:
                pass

        rfb_port = _free_port()
        x11vnc = subprocess.Popen(
            [
                "x11vnc",
                "-display",
                display,
                "-localhost",
                "-rfbport",
                str(rfb_port),
                "-nopw",
                "-forever",
                "-shared",
                "-noxdamage",
                "-repeat",
                "-cursor",
                "arrow",
            ],
            env=env,
            **_popen_kwargs(),
        )
        session.processes.append(x11vnc)
        if not _wait_port(rfb_port, timeout=10):
            raise LiveError("A képernyőmegosztás (x11vnc) nem indult el.")

        ws_port = _free_port()
        websockify = subprocess.Popen(
            [
                "websockify",
                f"127.0.0.1:{ws_port}",
                f"127.0.0.1:{rfb_port}",
            ],
            env=env,
            **_popen_kwargs(),
        )
        session.processes.append(websockify)
        if not _wait_port(ws_port, timeout=10):
            raise LiveError("A noVNC WebSocket hid nem indult el.")
        session.rfb_port = rfb_port
        session.ws_port = ws_port
        with session.lock:
            session.ws_ready = True
        log.info(
            "Böngészős bejelentkezés display=%s rfb=%s ws=%s",
            display,
            rfb_port,
            ws_port,
        )
