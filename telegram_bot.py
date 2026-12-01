import argparse
import json
import os
import sys
import time
from datetime import datetime, time as wall_time, timedelta
from urllib.error import URLError
from urllib.request import Request, urlopen
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import psycopg

from operations import grafana_link, init_operations, reauth_link, reauth_origin, request_sync
from receipts import month_start


TZ = ZoneInfo("Asia/Yekaterinburg")
STORES = {"D": "Пятёрочка", "S": "Перекрёсток"}
MONTH_NAMES = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)
HELP = (
    "/status — состояние воркера и последний успешный импорт\n"
    "/stats — расходы с начала месяца\n"
    "/stats prev — расходы за прошлый месяц\n"
    "/grafana — дашборд расходов\n"
    "/sync — запустить синхронизацию\n"
    "/reauth — восстановить сессию X5ID"
)
REAUTH = (
    "Для восстановления открой официальное окно X5ID командой x5.py --login на своём компьютере. "
    "Затем выполни worker.py --export-session и передай файл в воркер по SSH "
    "командой из раздела «Восстановление сессии X5» в README. "
    "После проверки файла воркер сам запустит импорт. SMS-код вводится только в окне X5ID."
)


class TelegramError(Exception):
    pass


class Telegram:
    def __init__(self, token, chat=None):
        self.api = f"https://api.telegram.org/bot{token}/"
        self.chat = chat

    def call(self, method, **params):
        request = Request(self.api + method, data=json.dumps(params).encode("utf-8"),
                          headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urlopen(request, timeout=30) as response:
                body = json.load(response)
            if not body.get("ok"):
                raise TelegramError()
            return body["result"]
        except (URLError, TimeoutError, ValueError, KeyError) as error:
            # HTTP errors can include the token in the URL.
            raise TelegramError() from error

    def updates(self, offset):
        return self.call("getUpdates", offset=offset, timeout=20, allowed_updates=["message"])

    def send(self, message):
        self.call("sendMessage", chat_id=self.chat, text=message, link_preview_options={"is_disabled": True})


def private_sender(update):
    message = update.get("message", {})
    chat = message.get("chat", {})
    user = message.get("from", {})
    return chat.get("id") if chat.get("type") == "private" and chat.get("id") == user.get("id") else None


def rubles(value):
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def monthly_stats(db, now, *, previous=False):
    now = now.astimezone(TZ)
    first = month_start(now.date(), -1 if previous else 0)
    end = datetime.combine(month_start(now.date()), wall_time.min, TZ) if previous else now
    last_day = end.date() - timedelta(days=1) if previous else now.date()
    span = (datetime.combine(first, wall_time.min, TZ), end)
    count, total = db.execute("""
        SELECT count(*) FILTER (WHERE paid >= 0), coalesce(sum(paid),0) FROM purchase_totals
        WHERE created >= %s AND created < %s
    """, span).fetchone()
    groups = db.execute("""
        SELECT coalesce(spend_group,'Без группы'), sum(paid) FROM purchase_items
        WHERE created >= %s AND created < %s AND paid IS NOT NULL
        GROUP BY 1 ORDER BY 2 DESC LIMIT 5
    """, span).fetchall()
    lines = [
        f"Расходы X5 · {MONTH_NAMES[first.month - 1]} {first.year}",
        f"Период: {first:%d.%m.%Y} – {last_day:%d.%m.%Y}",
        f"Чеков: {count} · Сумма: {rubles(total)}",
    ]
    lines.extend(f"• {name} — {rubles(amount)}" for name, amount in groups)
    return first, "\n".join(lines)


def status_row(db):
    return db.execute(
        "SELECT state, heartbeat, last_success, sync_requested FROM worker_status WHERE id=1"
    ).fetchone()


def status_text(db, now):
    state, heartbeat, success, queued = status_row(db)
    names = {
        "pending": "ожидает запуска", "running": "синхронизируется", "ok": "работает",
        "login_required": "нужен вход в X5ID", "error": "ошибка синхронизации",
    }
    limit = timedelta(minutes=15 if state == "running" else 2)
    worker = names.get(state, state) if now - heartbeat < limit else "давно не выходил на связь"
    last = success.astimezone(TZ).strftime("%d.%m.%Y %H:%M") if success else "ещё не было"
    return f"Telegram-бот на связи.\nВоркер X5 — {worker}.\nПоследний удачный импорт — {last}." + (
        "\nЗапуск в очереди." if queued else ""
    )


def command_reply(db, update, chat, now):
    if private_sender(update) != chat:
        return None
    text = update["message"].get("text", "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0] if text else ""
    if command == "/status":
        return status_text(db, now)
    if command == "/stats":
        args = text.split(maxsplit=1)[1:]
        if args and args[0].strip().lower() not in ("prev", "прошлый"):
            return "Используй /stats для текущего месяца или /stats prev для прошлого."
        return monthly_stats(db, now, previous=bool(args))[1]
    if command == "/grafana":
        url = os.getenv("X5_GRAFANA_URL", "").strip()
        try:
            parts = urlsplit(url)
            if (parts.scheme in ("http", "https") and parts.hostname and not parts.username
                    and not parts.password and not any(char.isspace() for char in url)):
                if os.getenv("X5_GRAFANA_GATE") == "1":
                    origin = reauth_origin(f"{parts.scheme}://{parts.netloc}")
                    url = grafana_link(db, origin)
                return f"Дашборд расходов X5\n{url}"
        except ValueError:
            pass
        return "Ссылка на Grafana ещё не настроена. Укажи адрес дашборда в X5_GRAFANA_URL."
    if command == "/sync":
        request_sync(db)
        return "Запуск поставлен в очередь. Результат смотри в /status."
    if command == "/reauth":
        origin = os.getenv("X5_REAUTH_URL", "").strip()
        if origin:
            try:
                url = reauth_link(db, reauth_origin(origin))
            except ValueError:
                return "Адрес входа с телефона задан неверно. Проверь X5_REAUTH_URL."
            return f"Открой одноразовую ссылку и пройди вход X5ID. Ссылка действует 10 минут.\n{url}"
        return REAUTH
    if command in ("/start", "/help"):
        return HELP
    return None


def send_once(db, bot, key, message):
    if db.execute("SELECT 1 FROM telegram_delivery WHERE key=%s", (key,)).fetchone():
        return
    bot.send(message)
    db.execute("INSERT INTO telegram_delivery (key) VALUES (%s) ON CONFLICT DO NOTHING", (key,))


def notifications(db, bot, now):
    state, _, success, _ = status_row(db)
    if state == "login_required":
        send_once(db, bot, f"login:{success}", "Сессия X5 требует входа. Используй /reauth.")
    month = month_start(now.date())
    if not success or success.astimezone(TZ).date() < month:
        return
    last_month, report = monthly_stats(db, now, previous=True)
    send_once(db, bot, f"stats:{last_month}", report)
    plans = db.execute(
        "SELECT store, saved_categories FROM category_plans WHERE month=%s", (month,)
    )
    for store, saved in plans:
        names = [row["name"] for row in saved if row.get("name")]
        if names:
            message = f"X5 подтвердил категории на {month:%m.%Y} · {STORES.get(store, store)}\n"
            send_once(db, bot, f"saved:{month}:{store}", message + "\n".join(f"• {name}" for name in names))


def serve(db, bot):
    init_operations(db)
    if not db.execute("SELECT pg_try_advisory_lock(12305, 3)").fetchone()[0]:
        raise TelegramError()
    row = db.execute("SELECT next_update FROM telegram_cursor WHERE id=1").fetchone()
    offset = row[0] if row else 0
    bot.call("setMyCommands", commands=[
        {"command": command, "description": desc} for command, desc in (
            ("status", "Состояние воркера"), ("stats", "Расходы с начала месяца"),
            ("grafana", "Дашборд расходов"),
            ("sync", "Запустить синхронизацию"), ("reauth", "Восстановить сессию X5ID"),
        )
    ])
    while True:
        now = datetime.now(TZ)
        notifications(db, bot, now)
        for update in bot.updates(offset):
            reply = command_reply(db, update, bot.chat, datetime.now(TZ))
            if reply:
                bot.send(reply)
            offset = update["update_id"] + 1
            db.execute("""
                INSERT INTO telegram_cursor (id, next_update) VALUES (1, %s)
                ON CONFLICT (id) DO UPDATE SET next_update=excluded.next_update
            """, (offset,))


def main():
    parser = argparse.ArgumentParser(description="Telegram-бот X5")
    parser.add_argument("--chat-id", action="store_true", help="показать ID личного чата после /start")
    args = parser.parse_args()
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        parser.error("Задай TELEGRAM_BOT_TOKEN.")
    if args.chat_id:
        for update in Telegram(token).updates(0):
            chat = private_sender(update)
            if chat and update["message"].get("text") == "/start":
                print(chat)
        return
    try:
        chat = int(os.getenv("TELEGRAM_CHAT_ID", ""))
        if chat <= 0:
            raise ValueError()
    except ValueError:
        parser.error("Задай числовой TELEGRAM_CHAT_ID личного чата.")
    bot = Telegram(token, chat)
    while True:
        try:
            with psycopg.connect(autocommit=True, connect_timeout=5) as db:
                serve(db, bot)
        except (TelegramError, psycopg.Error) as error:
            print(f"Telegram-бот: {type(error).__name__}. Повтор через 15 секунд.", file=sys.stderr, flush=True)
            time.sleep(15)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except TelegramError:
        print("Telegram API недоступен. Проверь токен и наличие другого экземпляра бота.", file=sys.stderr)
        sys.exit(1)
