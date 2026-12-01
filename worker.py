import argparse
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, time as wall_time, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb
from playwright.sync_api import Error as BrowserError, expect, sync_playwright

from operations import heartbeat, init_operations, request_sync, update_status
from planning import SpendRules, historical_spending, rank_offers, read_offer_plan
from receipts import fetch_receipts, month_start, store_receipts
from x5 import (
    CABINET, CATEGORIES, MONTHS, RATE, STORES, AuthenticationRequired, CabinetError,
    open_categories, profile_path, read_balance,
)


ROOT = Path(__file__).resolve().parent
TZ = ZoneInfo("Asia/Yekaterinburg")
BRANDS = dict(zip(("D", "S"), STORES))
WRITE_PATH = urlparse(CATEGORIES).path + ".data"


def save_session(context, path):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            json.dump(context.storage_state(indexed_db=True), file)
        except BaseException:
            file.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def refresh_session(context, now):
    cookies = [c for c in context.cookies(CABINET) if c["name"] == "__keycloak_session"]
    if not cookies or max(c["expires"] for c in cookies) - now.timestamp() > 2 * 86400:
        return
    response = context.request.get(
        "https://x5club.ru/auth/token_refresh.data",
        params={"_routes": "routes/auth.token_refresh"}, max_redirects=0, max_retries=0,
    )
    if not response.ok or "expiresAt" not in response.text():
        raise AuthenticationRequired("X5ID не продлил сессию. Обнови файл сессии после входа.")
    renewed = [c["expires"] for c in context.cookies(CABINET) if c["name"] == "__keycloak_session"]
    if not renewed or max(renewed) <= max(c["expires"] for c in cookies):
        raise AuthenticationRequired("После обновления X5ID срок cookie не увеличился.")
    print("Сессия X5 продлена.", file=sys.stderr, flush=True)


def apply_categories(page, month, code, recommendations):
    main = open_categories(page, MONTHS[month.month - 1])
    tab = main.get_by_role("button", name=BRANDS[code], exact=True)
    tab.click()
    expect(tab).to_have_class(re.compile(r"(?:^|\s)_selected_"))
    if read_offer_plan(page)[code]["saved"] or main.locator('[role="checkbox"][aria-checked="true"]').count():
        raise CabinetError("Выбор в кабинете уже изменился. Автоматическая отправка остановлена.")
    ids = {row["id"] for row in recommendations}
    for row in recommendations:
        card = main.get_by_role("button", name=RATE).filter(
            has=page.get_by_role("heading", name=row["name"], exact=True)
        )
        checkbox = card.locator("..").locator('[role="checkbox"]')
        expect(checkbox).to_have_attribute("aria-checked", "false")
        expect(checkbox).to_be_enabled()
        checkbox.click()
        expect(checkbox).to_have_attribute("aria-checked", "true")
    if main.locator('[role="checkbox"][aria-checked="true"]').count() != len(ids):
        raise CabinetError("Количество галочек не совпало с планом.")

    def is_submission(request):
        url = urlparse(request.url)
        return request.method == "POST" and url.hostname == "x5club.ru" and url.path == WRITE_PATH

    sent = False

    def guard(route):
        nonlocal sent
        if not is_submission(route.request):
            route.fallback()
            return
        fields = parse_qs(route.request.post_data or "")
        categories = fields.get("categories", [])
        if (not sent and fields.get("codeTc") == [code] and fields.get("period") == ["current"]
                and len(categories) == 1 and set(categories[0].split(",")) == ids
                and len(categories[0].split(",")) == len(ids)):
            sent = True
            route.fallback()
        else:
            route.abort()

    save = main.get_by_role("button", name="Сохранить выбор", exact=True).filter(visible=True)
    expect(save).to_be_enabled()
    writes = "**/selectionFavoriteCategories.data*"
    page.route(writes, guard)
    try:
        try:
            with page.expect_response(lambda response: is_submission(response.request)) as result:
                save.click()
            result.value.finished()
        except BrowserError:
            # A lost response can still mean the server applied the selection.
            pass
        page.goto(CATEGORIES, wait_until="domcontentloaded")
        confirmed = read_offer_plan(page)[code]["saved"]
        if len(confirmed) != len(ids) or {row["goodsGroupUID"] for row in confirmed} != ids:
            raise CabinetError(f"X5 не подтвердил точный набор для «{BRANDS[code]}».")
        return confirmed
    finally:
        page.unroute(writes, guard)


def run_job(db, session_file, rules, months, apply_store):
    now = datetime.now(TZ)
    month = month_start(now.date())
    from_day = month_start(month, -months)
    start = datetime.combine(from_day, wall_time.min, TZ)
    end = datetime.combine(month, wall_time.min, TZ)
    if not session_file.is_file():
        raise AuthenticationRequired("Нет файла сессии X5. Сначала выполни --export-session.")
    with sync_playwright() as pw:
        with pw.chromium.launch(channel="chromium", headless=True) as browser:
            with browser.new_context(storage_state=str(session_file), locale="ru-RU",
                                     timezone_id=str(TZ), service_workers="block") as context:
                page = context.new_page()
                page.set_default_timeout(15_000)
                read_balance(page, login=False)
                refresh_session(context, now)
                # Persist rotated cookies before operations that may fail later.
                save_session(context, session_file)
                receipts = fetch_receipts(context.request, now.date(), months)
                store_receipts(db, receipts, TZ, rules.categorize)
                spending = historical_spending(db, start, end)

                page.goto(CATEGORIES, wait_until="domcontentloaded")
                report = {}
                for code, data in read_offer_plan(page).items():
                    amounts = spending.get(code, {})
                    total = sum(amounts.values())
                    mapped = sum(amount for group, amount in amounts.items() if group is not None)
                    coverage = round(float(mapped * 100 / total), 2) if total > 0 else 0
                    coverage = max(0, min(100, coverage))
                    picks = rank_offers(data["offers"], amounts, rules, months, data["limit"])
                    saved = data["saved"]
                    if apply_store == code and not saved and picks and len(picks) == data["limit"]:
                        if datetime.now(TZ).date().replace(day=1) != month:
                            raise CabinetError("Во время расчёта сменился месяц. Сохранение остановлено.")
                        saved = apply_categories(page, month, code, picks)
                    db.execute(
                        """INSERT INTO category_plans
                           (month, store, history_from, history_until, matched_pct, recommendations, saved_categories)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)
                           ON CONFLICT (month, store) DO UPDATE SET
                             updated_at=now(), history_from=excluded.history_from,
                             history_until=excluded.history_until, matched_pct=excluded.matched_pct,
                             recommendations=excluded.recommendations, saved_categories=excluded.saved_categories""",
                        (month, code, from_day, month, coverage, Jsonb(picks), Jsonb(saved)),
                    )
                    report[BRANDS[code]] = {"matched_pct": coverage, "recommended": picks, "saved": saved}
                save_session(context, session_file)
    return {"month": str(month)[:7], "receipts": len(receipts), "stores": report}


def import_session(path):
    try:
        state = json.load(sys.stdin)
    except ValueError as error:
        raise CabinetError("Ожидается JSON, созданный командой --export-session.") from error
    if not isinstance(state, dict) or not isinstance(state.get("cookies"), list):
        raise CabinetError("Ожидается файл сессии Playwright.")
    with psycopg.connect(autocommit=True) as db:
        init_operations(db)
        if not db.execute("SELECT pg_try_advisory_lock(12305, 1)").fetchone()[0]:
            raise CabinetError("Идёт синхронизация. Повтори загрузку сессии после её завершения.")
        with sync_playwright() as pw:
            with pw.chromium.launch(channel="chromium", headless=True) as browser:
                with browser.new_context(storage_state=state, locale="ru-RU") as context:
                    read_balance(context.new_page(), login=False)
                    save_session(context, path)
        update_status(db, "pending")
        request_sync(db)
    print("Сессия проверена, синхронизация поставлена в очередь.", flush=True)


def run_cycle(db, session_file, rules, args):
    init_operations(db)
    if not db.execute("SELECT pg_try_advisory_lock(12305, 1)").fetchone()[0]:
        print("Синхронизация уже выполняется.", file=sys.stderr, flush=True)
        return 2
    update_status(db, "running")
    try:
        result = run_job(db, session_file, rules, args.months, args.apply_store)
        update_status(db, "ok")
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0
    except (CabinetError, BrowserError, AssertionError, psycopg.Error, OSError, ValueError, KeyError) as error:
        detail = str(error) if isinstance(error, CabinetError) else type(error).__name__
        state = "login_required" if isinstance(error, AuthenticationRequired) else "error"
        update_status(db, state, detail)
        print(f"X5: {detail}", file=sys.stderr, flush=True)
        return 1


def wait_for_cycle():
    now = datetime.now(TZ)
    next_run = datetime.combine(now.date(), wall_time(9, 15), TZ)
    if next_run <= now:
        next_run += timedelta(days=1)
    while (remaining := (next_run - datetime.now(TZ)).total_seconds()) > 0:
        try:
            with psycopg.connect(autocommit=True, connect_timeout=5) as db:
                if heartbeat(db):
                    return
        except psycopg.Error:
            pass
        time.sleep(min(15, remaining))


def main():
    parser = argparse.ArgumentParser(description="Синхронизация чеков и план категорий X5")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--schedule", action="store_true")
    mode.add_argument("--export-session", action="store_true")
    mode.add_argument("--import-session", action="store_true")
    parser.add_argument("--months", type=int, choices=range(1, 13), default=int(os.getenv("X5_HISTORY_MONTHS", "2")))
    parser.add_argument("--apply-store", choices=BRANDS, default=os.getenv("X5_APPLY_STORE") or None)
    parser.add_argument("--profile", type=Path, default=profile_path())
    args = parser.parse_args()
    if args.apply_store is not None and args.apply_store not in BRANDS:
        parser.error("X5_APPLY_STORE должен быть D или S.")
    session_file = Path(os.getenv("X5_SESSION_FILE", ROOT / ".x5-state" / "session.json"))
    if args.export_session:
        with sync_playwright() as pw:
            with pw.chromium.launch_persistent_context(str(args.profile), channel="chromium", headless=True) as ctx:
                read_balance(ctx.pages[0], login=False)
                save_session(ctx, session_file)
        print("Сессия сохранена для контейнера.", flush=True)
        return 0
    if args.import_session:
        import_session(session_file)
        return 0

    rules = SpendRules(os.getenv("X5_RULES_FILE", ROOT / "rules.json"))
    while True:
        try:
            with psycopg.connect(autocommit=True, connect_timeout=5) as db:
                status = run_cycle(db, session_file, rules, args)
        except psycopg.Error:
            print("X5: PostgreSQL недоступен.", file=sys.stderr, flush=True)
            status = 1
        if args.once:
            return status
        wait_for_cycle()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    try:
        sys.exit(main())
    except (CabinetError, BrowserError, OSError, psycopg.Error) as error:
        print(f"X5: {error if isinstance(error, CabinetError) else type(error).__name__}", file=sys.stderr)
        sys.exit(1)
