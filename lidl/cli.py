"""Parancssori felület: python -m lidl <parancs>."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from . import config
from .api import ApiError, LidlClient, fetch_all, refresh_pending_points
from .auth import AuthError, TokenStore, login_capture, login_manual
from .catalog import CATALOG_FILENAME, load_catalog, save_catalog, sync_catalog
from .export import export_index
from .receipt import enrich_receipts, receipt_datetime, receipt_total
from .render import render_receipts
from .warranty import (
    OVERRIDES_FILENAME,
    build_warranty_rows,
    export_warranty_excel,
    load_overrides,
)

ROOT = config.ROOT
DATA_DIR = config.DATA_DIR
OUTPUT_DIR = config.OUTPUT_DIR

DEFAULT_COUNTRY = config.COUNTRY
DEFAULT_LANGUAGE = config.LANGUAGE


def token_store(country: str) -> TokenStore:
    return TokenStore(DATA_DIR / f"token_{country.upper()}.json")


def receipts_dir(country: str) -> Path:
    return DATA_DIR / "receipts" / country.upper()


def load_receipts(country: str) -> list[dict]:
    path = receipts_dir(country)
    receipts: list[dict] = []
    for file in sorted(path.glob("*.json")):
        try:
            receipts.append(json.loads(file.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            print(f"Figyelem: kihagytam egy olvashatatlan fájlt ({file.name}): {exc}")
    receipts.sort(key=lambda item: receipt_datetime(item) or datetime.min, reverse=True)
    return enrich_receipts(receipts)


def require_login(country: str) -> None:
    if not token_store(country).exists():
        raise AuthError(
            "Nincs mentett bejelentkezés. Először futtasd: python -m lidl login"
        )


def refresh_points_snapshot(country: str, receipts: list[dict] | None = None) -> dict:
    """Lekéri a pont-egyenleget és elmenti a felületnek a pillanatképet."""
    from .points import (
        SNAPSHOT_FILENAME,
        build_snapshot,
        latest_store_code,
        load_points_receipts,
        save_snapshot,
    )

    client = LidlClient(token_store(country))
    updated = refresh_pending_points(client, receipts_dir(country))
    if receipts is None or updated.get("refreshed"):
        receipts = load_points_receipts(receipts_dir(country))
    model = client.points(latest_store_code(receipts))
    snapshot = build_snapshot(model, receipts)
    save_snapshot(DATA_DIR / SNAPSHOT_FILENAME, snapshot)
    return snapshot


def cmd_login(args: argparse.Namespace) -> int:
    store = token_store(args.country)
    if store.exists() and not args.force:
        print(f"Már van mentett bejelentkezés: {store.path}")
        print("Új tokenhez futtasd: python -m lidl login --force")
        return 0
    if args.manual:
        login_manual(
            store,
            country=args.country,
            language=args.language,
            incognito=args.incognito,
            open_browser_window=not args.no_browser,
        )
    else:
        if args.no_browser:
            mode = "no-browser"
        elif args.clean:
            mode = "clean"
        elif args.incognito:
            mode = "incognito"
        else:
            mode = "default"
        login_capture(
            store,
            country=args.country,
            language=args.language,
            mode=mode,
            timeout=args.timeout,
        )
    return 0


def _fetch_once(args: argparse.Namespace) -> dict:
    require_login(args.country)
    client = LidlClient(token_store(args.country))
    return fetch_all(
        client,
        receipts_dir(args.country),
        force=args.full,
        limit=args.limit,
        delay=args.delay,
    )


def _render_receipts_by_id(
    ids: list[str], country: str, quality: int = 90
) -> dict:
    """Csak a megadott (frissen letöltött) nyugták PDF-jeit készíti el."""
    from .api import safe_id

    rows: list[dict] = []
    for ticket_id in ids:
        path = receipts_dir(country) / f"{safe_id(ticket_id)}.json"
        try:
            rows.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    if not rows:
        return {"done": 0, "skipped": 0, "errors": []}
    enrich_receipts(rows)
    stats = render_receipts(
        rows,
        OUTPUT_DIR,
        formats=("pdf",),
        force=False,
        logo_cache_dir=DATA_DIR,
        quality=quality,
    )
    print(
        f"  PDF: {stats['done']} elkészült, {stats['skipped']} kihagyva, "
        f"{len(stats['errors'])} hiba"
    )
    for receipt_id, error in stats["errors"][:5]:
        print(f"  - {receipt_id}: {error}")
    return stats


def refresh_derived(args: argparse.Namespace) -> None:
    """A nyugtákból származó fájlok: Excel/CSV jegyzék és garancia kimutatás."""
    print()
    cmd_export(args)
    cmd_warranty(args)


def cmd_fetch(args: argparse.Namespace) -> int:
    try:
        stats = _fetch_once(args)
    except AuthError as exc:
        if getattr(args, "no_auto_login", False):
            raise
        print(f"\nA token nem használható ({exc}). Bejelentkezés következik...")
        login_capture(
            token_store(args.country),
            country=args.country,
            language=args.language,
        )
        stats = _fetch_once(args)
    print()
    print(f"Nyugták az API szerint: {stats['total']}")
    print(f"Újonnan letöltve:      {stats['downloaded']}")
    print(f"Kihagyva (már megvolt): {stats['skipped']}")
    if stats["errors"]:
        print(f"Hibás nyugták:         {len(stats['errors'])}")
        for ticket_id, error in stats["errors"][:10]:
            print(f"  - {ticket_id}: {error}")
    new_ids = stats.get("new_ids") or []
    if new_ids and not getattr(args, "json_only", False):
        print(f"\nPDF renderelése {len(new_ids)} új nyugtához...")
        _render_receipts_by_id(new_ids, args.country, quality=getattr(args, "quality", 90))
        refresh_derived(args)
    try:
        snapshot = refresh_points_snapshot(args.country)
    except (AuthError, ApiError) as exc:
        print(f"Lidl Pontok: nem frissült ({str(exc).splitlines()[0][:120]})")
    else:
        balance = f"{int(snapshot.get('balance') or 0):,}".replace(",", " ")
        print(f"Lidl Pontok: {balance} pont (pillanatkép mentve)")
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    receipts = load_receipts(args.country)
    if not receipts:
        print("Nincs letöltött nyugta. Futtasd előbb: python -m lidl fetch")
        return 1
    if args.limit:
        receipts = receipts[: args.limit]
    formats: tuple[str, ...]
    if args.format == "both":
        formats = ("pdf", "jpg")
    else:
        formats = (args.format,)
    stats = render_receipts(
        receipts,
        OUTPUT_DIR,
        formats=formats,
        force=args.force,
        logo_cache_dir=DATA_DIR,
        quality=args.quality,
    )
    print()
    print(f"Renderelve: {stats['done']}, kihagyva: {stats['skipped']}, hiba: {len(stats['errors'])}")
    for receipt_id, error in stats["errors"][:10]:
        print(f"  - {receipt_id}: {error}")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    receipts = load_receipts(args.country)
    if not receipts:
        print("Nincs letöltött nyugta. Futtasd előbb: python -m lidl fetch")
        return 1
    paths = export_index(receipts, OUTPUT_DIR, OUTPUT_DIR, country=args.country.upper())
    print("Jegyzék elkészült:")
    for path in paths.values():
        print(f"  {path}")
    return 0


def cmd_warranty(args: argparse.Namespace) -> int:
    receipts = load_receipts(args.country)
    if not receipts:
        print("Nincs letöltött nyugta. Futtasd előbb: python -m lidl fetch")
        return 1
    catalog_path = DATA_DIR / CATALOG_FILENAME
    first_time = not catalog_path.is_file()
    catalog = load_catalog(catalog_path)
    if sync_catalog(catalog, receipts, bootstrap_approved=first_time):
        save_catalog(catalog_path, catalog)
    rows = build_warranty_rows(
        receipts,
        OUTPUT_DIR,
        overrides=load_overrides(DATA_DIR / OVERRIDES_FILENAME),
        catalog=catalog,
    )
    output = getattr(args, "output", None) or (
        OUTPUT_DIR / f"muszaki_garancia_{args.country.upper()}.xlsx"
    )
    requested = Path(output)
    path = export_warranty_excel(rows, requested)
    active = sum(1 for row in rows if row["status"] == "Aktív")
    print("Műszaki garancia kimutatás elkészült:")
    print(f"  {path}")
    if path != requested:
        print("  FIGYELEM: a fő Excel zárolva volt (valószínűleg nyitva van")
        print("           Excelben), ezért időbélyeges néven mentettem.")
    print(f"  Összes érintett tétel: {len(rows)}")
    print(f"  Aktív garancia:        {active}")
    print(f"  Lejárt garancia:       {len(rows) - active}")
    return 0


def cmd_all(args: argparse.Namespace) -> int:
    require_login(args.country)
    # A fetch itt csak a JSON-t töltse le: a render/export/garancia külön lépés,
    # így nem generálódnak kétszer.
    previous = getattr(args, "json_only", False)
    args.json_only = True
    try:
        fetch_code = cmd_fetch(args)
    finally:
        args.json_only = previous
    if fetch_code:
        return fetch_code
    render_code = cmd_render(args)
    if render_code:
        return render_code
    export_code = cmd_export(args)
    if export_code:
        return export_code
    return cmd_warranty(args)


def cmd_points(args: argparse.Namespace) -> int:
    """Lidl Pontok: egyenleg az API-ból + statisztika a nyugtákból."""
    from .points import (
        earned_stats,
        expiry_batches,
        remaining_expiries,
    )

    receipts = load_receipts(args.country)
    stats = earned_stats(receipts)
    balance: int | None = None
    rewards: list[dict] = []
    api_error = ""
    if not args.no_api:
        try:
            snapshot = refresh_points_snapshot(args.country, receipts)
            balance = int(snapshot.get("balance") or 0)
            rewards = snapshot.get("rewards") or []
            # A frissítés jóváírttá tehetett függő nyugtákat: újratöltjük.
            receipts = load_receipts(args.country)
            stats = earned_stats(receipts)
        except (AuthError, ApiError) as exc:
            api_error = str(exc)

    plan = remaining_expiries(
        expiry_batches(receipts), balance if balance is not None else stats["total"]
    )

    if args.json:
        print(
            json.dumps(
                {
                    "balance": balance,
                    "api_error": api_error,
                    "earned": stats,
                    "expiry": plan,
                    "rewards": rewards,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    def num(value: int) -> str:
        return f"{value:,}".replace(",", " ")

    print("Lidl Pontok")
    print("=" * 46)
    if balance is not None:
        print(f"Egyenleg (API):      {num(balance)} pont   <- ez az érvényes, felhasználható pont")
    else:
        print("Egyenleg (API):      nem sikerült lekérni")
        if api_error:
            print(f"  ok: {api_error.splitlines()[0][:150]}")
    print()
    if not stats["receipts"]:
        print("A letöltött nyugták között nincs pont-adat.")
        print("(A Lidl Pontok 2026. július 2-án indult; előtte nincs ilyen mező.)")
        return 0

    print(f"Nyugtákból számolt bruttó ({stats['first']} – {stats['last']}, {stats['receipts']} nyugta):")
    print(f"  Szerzett pont:     {num(stats['total'])}")
    print(f"  Jóváírva:          {num(stats['available'])}")
    print(f"  Függőben:          {num(stats['pending'])}")
    if balance is not None and stats["total"] >= balance:
        print(f"  Különbség:         {num(stats['total'] - balance)}")
        print("    (beváltott jutalom, levonás vagy visszavonás – a nyugtákból nem")
        print("     látszik, ezért az érvényes pont az API-egyenleg)")
    elif balance is not None:
        print(f"  Különbség:         {num(balance - stats['total'])} (az API több pontot mutat)")
        print("    (valószínűleg olyan nyugta, ami még nincs letöltve)")
    print()
    if plan["months"]:
        if balance is not None:
            print("Érvényesség (a mostani egyenlegre, FIFO szerint):")
        else:
            print("Érvényesség (az összes szerzett pontra, ha nem használtál volna el):")
        for row in plan["months"]:
            mark = "  (becsült)" if row["estimated"] else ""
            print(
                f"  {row['month']}   {num(row['points']):>8} pont"
                f"   ({row['expiry']}-ig){mark}"
            )
        first = plan["months"][0]
        print(f"  Legközelebb lejár: {first['expiry']} – {num(first['points'])} pont")
        if plan["dropped"]:
            print(
                f"  A legrégebbi kötegekből már felhasználva/lejárt: "
                f"{num(plan['dropped'])} pont"
            )
        if plan["surplus"]:
            print(
                f"  Az egyenleg {num(plan['surplus'])} ponttal több a nyugtákból "
                "számoltnál (pl. üdvözlő pont)."
            )
        print()
    print("Havi bontás:")
    for row in stats["monthly"]:
        print(f"  {row['month']}   {num(row['points']):>9} pont ({row['receipts']} nyugta)")
    if stats["pending_dates"]:
        print()
        print("Függőben, jóváírás napja:")
        for row in stats["pending_dates"]:
            print(f"  {row['date']}   {num(row['points']):>9} pont")
    if rewards:
        print()
        print("Jutalmak (a pont-katalógusból):")
        for row in rewards[:8]:
            title = row["title"] or row["id"]
            print(f"  {num(row['points']):>7} pont  {row['discount']:<5} {title[:48]}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    store = token_store(args.country)
    print(f"Bejelentkezés: {'van' if store.exists() else 'NINCS'} ({store.path})")
    receipts = load_receipts(args.country)
    print(f"Letöltött nyugták: {len(receipts)}")
    if receipts:
        dated = [item for item in receipts if receipt_datetime(item)]
        if dated:
            oldest = min(dated, key=receipt_datetime)
            newest = max(dated, key=receipt_datetime)
            print(f"Időszak: {receipt_datetime(oldest):%Y-%m-%d} – {receipt_datetime(newest):%Y-%m-%d}")
        total = sum(receipt_total(item) for item in receipts)
        print(f"Összeg: {total:,.0f} Ft".replace(",", " "))
    pdfs = list(OUTPUT_DIR.glob("*/*.pdf"))
    print(f"PDF fájlok: {len(pdfs)}")
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    """A régi helyi vezérlőpult helyén is a webes felület indul."""
    from .web.app import run_server

    run_server(host="127.0.0.1", port=args.port, open_browser=not args.no_open)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .web.app import run_server

    run_server(host=args.host, port=args.port, open_browser=args.open)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lidl",
        description="Lidl Plus elektronikus nyugták letöltése (nem hivatalos eszköz).",
    )
    parser.add_argument("--country", default=DEFAULT_COUNTRY, help="Országkód (alap: HU)")
    parser.add_argument("--language", default=DEFAULT_LANGUAGE, help="Nyelvkód (alap: hu)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    login = subparsers.add_parser("login", help="Bejelentkezés (automatikus callback-elfogással)")
    login.add_argument("--force", action="store_true", help="Új token kérése akkor is, ha van mentett")
    login.add_argument(
        "--manual",
        action="store_true",
        help="Kézi callback URL beillesztése (ha az automatikus elfogás nem működik)",
    )
    login.add_argument(
        "--clean",
        action="store_true",
        help="Friss, ideiglenes Chrome/Edge profil használata",
    )
    login.add_argument(
        "--incognito",
        action="store_true",
        help="Inkognitó ablak használata (friss profillal)",
    )
    login.add_argument(
        "--no-browser",
        action="store_true",
        help="Ne nyisson böngészőt; az URL-t a saját böngésződben nyisd meg",
    )
    login.add_argument(
        "--timeout",
        type=float,
        default=600,
        help="Várakozás a callbackre másodpercben (alap: 600)",
    )
    login.set_defaults(func=cmd_login)

    fetch = subparsers.add_parser("fetch", help="Nyugták letöltése")
    fetch.add_argument("--full", action="store_true", help="Minden nyugtát újra letölt")
    fetch.add_argument("--limit", type=int, default=None, help="Csak az első N nyugta (teszthez)")
    fetch.add_argument("--delay", type=float, default=0.25, help="Késleltetés nyugtánként mp-ben")
    fetch.add_argument(
        "--no-auto-login",
        action="store_true",
        help="Lejárt token esetén ne indítson automatikus bejelentkezést",
    )
    fetch.add_argument(
        "--json-only",
        action="store_true",
        help="Csak a JSON-t töltse le (ne készüljön PDF, jegyzék és garancia)",
    )
    fetch.set_defaults(func=cmd_fetch)

    render = subparsers.add_parser("render", help="Nyugták renderelése PDF/JPG fájlokká")
    render.add_argument("--format", choices=["pdf", "jpg", "both"], default="pdf")
    render.add_argument("--force", action="store_true", help="Meglévő fájlok felülírása")
    render.add_argument("--quality", type=int, default=90, help="JPG minőség (1-100)")
    render.add_argument("--limit", type=int, default=None, help="Csak az első N nyugta")
    render.set_defaults(func=cmd_render)

    export = subparsers.add_parser("export", help="CSV/Excel jegyzék készítése")
    export.set_defaults(func=cmd_export)

    warranty = subparsers.add_parser(
        "warranty", help="Műszaki cikk / szerszám 3 éves garancia Excel"
    )
    warranty.add_argument(
        "--output",
        type=Path,
        default=None,
        help="A kimeneti Excel útvonala (alap: nyugtak/muszaki_garancia_HU.xlsx)",
    )
    warranty.set_defaults(func=cmd_warranty)

    all_cmd = subparsers.add_parser(
        "all", help="Letöltés + renderelés + jegyzék + garancia kimutatás"
    )
    all_cmd.add_argument("--full", action="store_true", help="Minden nyugtát újra letölt")
    all_cmd.add_argument("--format", choices=["pdf", "jpg", "both"], default="pdf")
    all_cmd.add_argument("--force", action="store_true", help="Meglévő fájlok felülírása")
    all_cmd.add_argument("--quality", type=int, default=90)
    all_cmd.add_argument("--limit", type=int, default=None)
    all_cmd.add_argument("--delay", type=float, default=0.25)
    all_cmd.add_argument(
        "--no-auto-login",
        action="store_true",
        help="Lejárt token esetén ne indítson automatikus bejelentkezést",
    )
    all_cmd.set_defaults(func=cmd_all)

    status = subparsers.add_parser("status", help="Állapot összefoglaló")
    status.set_defaults(func=cmd_status)

    points = subparsers.add_parser(
        "points", help="Lidl Pontok: egyenleg és a nyugtákból számolt statisztika"
    )
    points.add_argument(
        "--no-api",
        action="store_true",
        help="Csak a letöltött nyugtákból számoljon (ne kérdezze le az egyenleget)",
    )
    points.add_argument(
        "--json",
        action="store_true",
        help="Gépileg olvasható JSON kimenet",
    )
    points.set_defaults(func=cmd_points)

    dashboard = subparsers.add_parser(
        "dashboard", help="Helyi böngészős vezérlőpult indítása (127.0.0.1)"
    )
    dashboard.add_argument("--port", type=int, default=8765, help="A helyi szerver portja")
    dashboard.add_argument(
        "--no-open",
        action="store_true",
        help="Ne nyissa meg automatikusan a böngészőt",
    )
    dashboard.set_defaults(func=cmd_dashboard)

    serve = subparsers.add_parser(
        "serve", help="Webes felület indítása (konténerben: 0.0.0.0)"
    )
    serve.add_argument(
        "--host", default=os.environ.get("LIDL_HOST", "0.0.0.0"), help="Figyelő cím"
    )
    serve.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("LIDL_PORT", "8765")),
        help="Port (alap: 8765)",
    )
    serve.add_argument("--open", action="store_true", help="Böngésző megnyitása induláskor")
    serve.set_defaults(func=cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config.ensure_dirs()
        return int(args.func(args) or 0)
    except (AuthError, ApiError) as exc:
        print(f"\nHiba: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nMegszakítva.", file=sys.stderr)
        return 130
