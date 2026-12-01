import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import expect, sync_playwright


CABINET = "https://x5club.ru/lk"
CATEGORIES = f"{CABINET}/loyalty/selectionFavoriteCategories"
STORES = ("Пятёрочка", "Перекрёсток")
MONTHS = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)
RATE = re.compile(r"(\d+(?:[.,]\d+)?)\s*%$")
GROUPED_NUMBER = r"\d+(?:[ \u00a0\u202f]\d{3})*"
POINTS = re.compile(rf"^Баланс\s*({GROUPED_NUMBER})\s+{GROUPED_NUMBER}(?:[.,]\d+)?\s*₽$")


class CabinetError(Exception):
    pass


class AuthenticationRequired(CabinetError):
    pass


def normalize(name):
    return " ".join(name.casefold().replace("ё", "е").split())


def read_preferences(path):
    with path.open(encoding="utf-8-sig") as file:
        preferences = json.load(file)
    if not isinstance(preferences, dict) or set(preferences) != set(STORES):
        raise CabinetError("В preferences.json нужны списки для Пятёрочки и Перекрёстка.")
    for store, names in preferences.items():
        if not isinstance(names, list) or any(
            not isinstance(name, str) or not normalize(name) for name in names
        ):
            raise CabinetError(f"В preferences.json для сети «{store}» нужен список названий.")
    return preferences


def recommend(offers, names):
    by_name = {}
    for offer in sorted(offers, key=lambda offer: offer["cashback_percent"]):
        by_name[normalize(offer["name"])] = offer
    unique_names = dict.fromkeys(map(normalize, names))
    return [by_name[name] for name in unique_names if name in by_name][:3]


def profile_path():
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "X5ClubReader" / "Chromium"
    local_data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return local_data / "x5-club-reader" / "chromium"


def read_balance(page, *, login):
    page.goto(CABINET, wait_until="domcontentloaded")
    balance = page.get_by_role("button", name="Перейти к балансу", exact=True)
    try:
        if not login:
            phone = page.get_by_role("textbox", name="Введите номер телефона")
            balance.or_(phone).first.wait_for(timeout=15_000)
            if phone.is_visible():
                raise AuthenticationRequired("X5ID требует вход. Запусти скрипт с --login.")
        expect(balance).to_have_text(POINTS, use_inner_text=True, timeout=300_000 if login else 15_000)
    except AssertionError as error:
        if urlparse(page.url).hostname == "id.x5.ru":
            raise AuthenticationRequired("X5ID требует вход. Запусти скрипт с --login.") from error
        raise CabinetError("Не удалось прочитать значение в блоке баланса.") from error
    except PlaywrightTimeout as error:
        if urlparse(page.url).hostname == "id.x5.ru":
            raise AuthenticationRequired("X5ID требует вход. Запусти скрипт с --login.") from error
        raise CabinetError("В кабинете не появился блок баланса.") from error
    text = " ".join(balance.inner_text().split())
    match = POINTS.fullmatch(text)
    if not match:
        raise CabinetError("Формат блока баланса изменился.")
    return int("".join(match[1].split()))


def parse_offers(cards):
    offers = []
    for name, card_text, checked, disabled in cards:
        match = RATE.search(card_text)
        if name and match:
            rate = float(match[1].replace(",", "."))
            offers.append({
                "name": name,
                "cashback_percent": int(rate) if rate.is_integer() else rate,
                "selectable": checked is not None and disabled != "true",
                "selected": checked == "true",
            })
    return offers


def read_offers(page, main):
    cards = main.get_by_role("button", name=RATE).filter(has=page.get_by_role("heading"))
    cards.first.wait_for()
    return parse_offers(cards.evaluate_all(
        """buttons => buttons.map(button => {
            const box = button.parentElement.querySelector('[role=checkbox]');
            return [
                button.querySelector('h2, h3, h4, [role=heading]')?.innerText.trim(),
                button.innerText.trim(),
                box?.getAttribute('aria-checked') ?? null,
                box?.getAttribute('aria-disabled') ?? null
            ];
        })"""
    ))


def close_promo(page):
    promo = page.get_by_role("dialog", name="Итоги 2026")
    if promo.is_visible():
        promo.get_by_role("button", name="Закрыть", exact=True).click()


def open_categories(page, month):
    page.goto(CATEGORIES, wait_until="domcontentloaded")
    main = page.get_by_role("main")
    first_tab = main.get_by_role("button", name=STORES[0], exact=True)
    first_tab.wait_for()
    close_promo(page)
    first_tab.click()
    month_tab = main.get_by_role("button", name=re.compile(rf"^{month}(?:\s+\d+)?$"))
    month_tab.click()
    return main


def read_categories(page, month):
    main = open_categories(page, month)
    first_store = read_offers(page, main)
    if not first_store:
        raise CabinetError(f"Нет доступных предложений в сети «{STORES[0]}».")

    previous_card = main.get_by_role("heading", name=first_store[0]["name"], exact=True)
    main.get_by_role("button", name=STORES[1], exact=True).click()
    previous_card.wait_for(state="hidden")
    second_store = read_offers(page, main)
    if not second_store:
        raise CabinetError(f"Нет доступных предложений в сети «{STORES[1]}».")
    return dict(zip(STORES, (first_store, second_store)))


def preview_selection(page, month, store, offers, priorities):
    eligible = [offer for offer in offers if offer["selectable"] and not offer["selected"]]
    names = [offer["name"] for offer in recommend(eligible, priorities)]
    if not names:
        raise CabinetError(f"В сети «{store}» нет доступных совпадений для пробного выбора.")
    main = open_categories(page, month)
    tab = main.get_by_role("button", name=store, exact=True)
    tab.click()
    expect(tab).to_have_class(re.compile(r"(?:^|\s)_selected_"))
    checkboxes = []
    for name in names:
        card = main.get_by_role("button", name=RATE).filter(
            has=page.get_by_role("heading", name=name, exact=True)
        )
        checkbox = card.locator("..").locator('[role="checkbox"]')
        expect(checkbox).to_have_attribute("aria-checked", "false")
        expect(checkbox).to_be_enabled()
        checkboxes.append(checkbox)

    page.context.set_offline(True)
    changed = []
    try:
        for checkbox in checkboxes:
            changed.append(checkbox)
            checkbox.click()
            expect(checkbox).to_have_attribute("aria-checked", "true")
        save = main.get_by_role("button", name="Сохранить выбор", exact=True).filter(visible=True)
        ready = save.count() == 1 and save.is_enabled()
    finally:
        for checkbox in reversed(changed):
            if checkbox.get_attribute("aria-checked") == "true":
                checkbox.click()
                expect(checkbox).to_have_attribute("aria-checked", "false")
    return {"store": store, "checked_in_browser": names, "save_enabled": ready, "submitted": False}


def main():
    parser = argparse.ArgumentParser(description="Баланс и любимые категории X5 Клуба")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--login", action="store_true", help="войти в X5ID в окне Chromium")
    mode.add_argument(
        "--preview-selection", choices=STORES,
        help="поставить и снять пробные галочки в указанной сети без сохранения",
    )
    parser.add_argument("--profile", type=Path, default=profile_path(), help="путь к профилю Chromium")
    parser.add_argument(
        "--preferences", type=Path, default=Path(__file__).with_name("preferences.json"),
        help="JSON со списками предпочтений",
    )
    args = parser.parse_args()
    try:
        preferences = read_preferences(args.preferences) if not args.login else None
        args.profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch_persistent_context(
                str(args.profile.resolve()), channel="chromium", headless=not args.login,
                locale="ru-RU", timezone_id="Asia/Yekaterinburg",
                service_workers="block" if args.preview_selection else "allow",
            )
            try:
                page = browser.pages[0]
                page.set_default_timeout(15_000)
                if args.login:
                    print("Войди через X5ID в открывшемся окне Chromium.", flush=True)
                balance = read_balance(page, login=args.login)
                if args.login:
                    print("Вход подтверждён. Профиль сохранён для следующего запуска.")
                    return 0
                now = datetime.now(ZoneInfo("Asia/Yekaterinburg"))
                month = MONTHS[now.month - 1]
                offers = read_categories(page, month)
                stores = {
                    store: {"offers": items, "recommended": recommend(items, preferences[store])}
                    for store, items in offers.items()
                }
                preview = None
                if args.preview_selection:
                    preview = preview_selection(
                        page, month, args.preview_selection,
                        offers[args.preview_selection], preferences[args.preview_selection],
                    )
            finally:
                browser.close()
        report = {
            "month": now.strftime("%Y-%m"),
            "balance_points": balance,
            "stores": stores,
        }
        if preview is not None:
            report["preview"] = preview
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    except (CabinetError, OSError, ValueError) as error:
        print(f"X5 Клуб: {error}", file=sys.stderr)
    except PlaywrightError as error:
        # Сообщения навигации могут содержать адреса с параметрами X5ID.
        if "Executable doesn't exist" in str(error):
            print("Установи Chromium командой python -m playwright install chromium.", file=sys.stderr)
        else:
            print("Не удалось открыть кабинет или дождаться его элементов.", file=sys.stderr)
    except AssertionError:
        print("Кабинет показал неожиданное состояние. Пробный выбор остановлен.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
