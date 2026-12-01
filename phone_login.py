import json
import os
import re
import secrets
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
from playwright.sync_api import Error as BrowserError, sync_playwright

from operations import (
    claim_reauth_link, has_grafana_session, init_operations, open_grafana_session,
    reauth_origin, request_sync, update_status,
)
from worker import save_session
from x5 import CABINET


PAGE = Path(__file__).with_name("phone_login.html").read_bytes()
GRAFANA_PAGE = Path(__file__).with_name("grafana_entry.html").read_bytes()
VIEWPORT = {"width": 420, "height": 780}
SITE_HOSTS = {"x5club.ru", "id.x5.ru"}
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
COOKIE = "__Host-x5-phone-login"
GRAFANA_COOKIE = "__Secure-x5-grafana"


class LoginServer(HTTPServer):
    def __init__(self, playwright, origin, state_path):
        super().__init__(("0.0.0.0", 3331), Handler)
        self.playwright = playwright
        self.origin = origin
        self.state_path = state_path
        self.browser = self.page = self.context = None
        self.session = None
        self.deadline = 0
        self.status = "idle"

    def close_browser(self):
        if self.browser:
            try:
                self.browser.close()
            except BrowserError:
                pass
        self.browser = self.page = self.context = None

    def service_actions(self):
        if self.session and time.monotonic() >= self.deadline:
            self.close_browser()
            self.session = None
            self.status = "idle"

    def start_login(self, token):
        self.service_actions()
        with psycopg.connect(autocommit=True, connect_timeout=5) as db:
            if not claim_reauth_link(db, token):
                return 410
        self.close_browser()
        self.session = secrets.token_urlsafe(32)
        self.deadline = time.monotonic() + 600
        self.status = "login"
        try:
            self.browser = self.playwright.chromium.launch(channel="chromium", headless=True)
            self.context = self.browser.new_context(
                locale="ru-RU", viewport=VIEWPORT, service_workers="block", accept_downloads=False,
            )
            self.page = self.context.new_page()
            self.page.set_default_timeout(5_000)
            self.page.route("**/*", self.guard_navigation)
            self.context.on("page", lambda page: page.close() if page is not self.page else None)
            self.page.goto(CABINET, wait_until="domcontentloaded", timeout=12_000)
        except BrowserError:
            self.close_browser()
            self.session = None
            self.status = "idle"
            return 503
        return 200

    def guard_navigation(self, route):
        request = route.request
        if request.is_navigation_request():
            url = urlsplit(request.url)
            if url.scheme != "https" or url.hostname not in SITE_HOSTS:
                route.abort()
                return
        route.continue_()

    def check_login(self):
        if (self.status != "login" or urlsplit(self.page.url).hostname != "x5club.ru"
                or not self.page.get_by_role("button", name="Перейти к балансу", exact=True).is_visible()):
            return
        with psycopg.connect(autocommit=True, connect_timeout=5) as db:
            if not db.execute("SELECT pg_try_advisory_lock(12305, 1)").fetchone()[0]:
                return
            save_session(self.context, self.state_path)
            update_status(db, "pending")
            request_sync(db)
        self.close_browser()
        self.status = "done"


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(8)
        super().setup()

    def log_message(self, *_):
        pass

    def reply(self, status, body=b"", content_type="application/json", cookie=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; form-action 'none'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        self.server.service_actions()
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        ticket = cookie.get(COOKIE)
        return bool(ticket and self.server.session and
                    secrets.compare_digest(ticket.value, self.server.session))

    def do_GET(self):
        try:
            if self.path == "/":
                self.reply(200, PAGE, "text/html; charset=utf-8")
            elif self.path == "/grafana-entry":
                self.reply(200, GRAFANA_PAGE, "text/html; charset=utf-8")
            elif self.path == "/grafana-access":
                ticket = SimpleCookie(self.headers.get("Cookie", "")).get(GRAFANA_COOKIE)
                if not ticket or not TOKEN.fullmatch(ticket.value):
                    self.reply(401)
                    return
                with psycopg.connect(autocommit=True, connect_timeout=5) as db:
                    self.reply(204 if has_grafana_session(db, ticket.value) else 401)
            elif self.path in ("/status", "/frame"):
                if not self.authorized():
                    self.reply(401)
                    return
                self.server.check_login()
                if self.path == "/status":
                    self.reply(200, json.dumps({"state": self.server.status}).encode())
                elif self.server.status == "login":
                    self.reply(200, self.server.page.screenshot(type="jpeg", quality=60), "image/jpeg")
                else:
                    self.reply(204)
            else:
                self.reply(404)
        except (BrowserError, OSError, psycopg.Error):
            self.reply(503)

    def do_POST(self):
        if self.headers.get("Origin") != self.server.origin or self.headers.get("Content-Type") != "application/json":
            self.reply(403)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 2048:
                self.reply(400)
                return
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                self.reply(400)
                return
            if self.path in ("/claim", "/grafana-session"):
                token = data.get("token")
                if not isinstance(token, str) or not TOKEN.fullmatch(token):
                    self.reply(400)
                    return
                if self.path == "/grafana-session":
                    with psycopg.connect(autocommit=True, connect_timeout=5) as db:
                        session = open_grafana_session(db, token)
                    cookie = f"{GRAFANA_COOKIE}={session}; Secure; HttpOnly; SameSite=Lax; Path=/grafana/; Max-Age=28800"
                    self.reply(204 if session else 410, cookie=cookie if session else None)
                    return
                status = self.server.start_login(token)
                cookie = f"{COOKIE}={self.server.session}; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age=600"
                self.reply(status, cookie=cookie if status == 200 else None)
                return
            if self.path != "/input" or not self.authorized():
                self.reply(403)
                return
            self.server.check_login()
            if self.server.status != "login":
                self.reply(409)
                return
            self.input_action(data)
        except (ValueError, KeyError, TypeError):
            self.reply(400)
        except (BrowserError, OSError, psycopg.Error):
            self.reply(503)

    def input_action(self, data):
        page = self.server.page
        kind = data.get("kind")
        if (kind == "tap" and type(data.get("x")) is int and type(data.get("y")) is int
                and 0 <= data["x"] < VIEWPORT["width"] and 0 <= data["y"] < VIEWPORT["height"]):
            page.mouse.click(data["x"], data["y"])
        elif kind == "text" and isinstance(data.get("text"), str) and len(data["text"]) <= 64:
            page.keyboard.insert_text(data["text"])
        elif kind == "key" and data.get("key") in ("Backspace", "Enter", "Tab"):
            page.keyboard.press(data["key"])
        elif kind == "scroll" and data.get("direction") in ("up", "down"):
            page.mouse.move(VIEWPORT["width"] // 2, VIEWPORT["height"] // 2)
            page.mouse.wheel(0, 410 if data["direction"] == "down" else -410)
        else:
            self.reply(400)
            return
        self.reply(204)


def main():
    origin = reauth_origin(os.environ["X5_REAUTH_URL"])
    with psycopg.connect(autocommit=True, connect_timeout=5) as db:
        init_operations(db)
    with sync_playwright() as pw:
        with LoginServer(pw, origin, Path(os.environ["X5_SESSION_FILE"])) as server:
            try:
                server.serve_forever()
            finally:
                server.close_browser()


if __name__ == "__main__":
    main()
