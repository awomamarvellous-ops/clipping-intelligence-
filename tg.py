"""Minimal Telegram Bot API client (plain HTTPS via httpx). Bot token never leaves the server."""
import html as _html
import logging
import re
import time

log = logging.getLogger("tg")

COMMANDS = [
    ("start", "Open the studio"), ("projects", "View your projects"), ("newproject", "Create a project"),
    ("addvideo", "Add YouTube links"), ("analyze", "Analyse videos"), ("clips", "Your selected cuts"), ("history", "Previous results"),
    ("settings", "Preferences"), ("help", "How it works"),
]


class TelegramError(Exception):
    def __init__(self, message, code=None, retry_after=None):
        super().__init__(message)
        self.code, self.retry_after = code, retry_after


class Telegram:
    def __init__(self, token: str, http=None, sleep=time.sleep):
        self.sleep = sleep
        if http is None:
            import httpx
            http = httpx
        self.http, self.api = http, f"https://api.telegram.org/bot{token}"
        self.files = f"https://api.telegram.org/file/bot{token}"

    def call(self, method, _t=40, **params):
        """One Bot API call. If Telegram says 'too many requests' we wait as long as it asks (bounded) and retry."""
        for attempt in range(3):
            r = self.http.post(f"{self.api}/{method}", json=params, timeout=_t)
            data = r.json()
            if data.get("ok"):
                return data["result"]
            retry_after = (data.get("parameters") or {}).get("retry_after")
            err = TelegramError(data.get("description", "Telegram error"), data.get("error_code"), retry_after)
            if err.code == 429 and attempt < 2:
                log.warning("Telegram rate limit on %s; waiting %ss", method, retry_after or 1)
                self.sleep(min(float(retry_after or 1), 30))
                continue
            raise err
        raise TelegramError("Telegram call failed")

    @staticmethod
    def _plain(text):
        return _html.unescape(re.sub(r"<[^>]+>", "", text))

    @staticmethod
    def _no_urls(keyboard):
        rows = [[b for b in row if "url" not in b] for row in keyboard]
        return [r for r in rows if r]

    def _deliver(self, method, base, text, keyboard, clear_markup):
        """Send/edit with two safety nets: drop URL buttons Telegram rejects, and fall back to plain
        text if the HTML can't be parsed. A screen should degrade, never disappear."""
        def params(txt, kb, html):
            if len(txt) > 4096:  # Telegram's hard limit; a cut message beats a lost one
                txt = txt[:4000] + "\n…"
            p = dict(base, text=txt, link_preview_options={"is_disabled": True})
            if html:
                p["parse_mode"] = "HTML"
            if kb:
                p["reply_markup"] = {"inline_keyboard": kb}
            elif clear_markup:
                p["reply_markup"] = {"inline_keyboard": []}  # edits: explicitly remove old buttons
            return p

        html, kb = True, keyboard
        for _ in range(3):
            try:
                return self.call(method, **params(text if html else self._plain(text), kb, html))
            except TelegramError as exc:
                msg = str(exc).lower()
                if "button" in msg and kb and any("url" in b for r in kb for b in r):
                    log.warning("Telegram rejected a URL button (%s); retrying without URL buttons", exc)
                    kb = self._no_urls(kb)
                elif "parse entities" in msg and html:
                    log.warning("Telegram couldn't parse HTML (%s); retrying as plain text", exc)
                    html = False
                else:
                    raise
        raise TelegramError("Could not deliver message")

    def send(self, chat_id, text, keyboard=None):
        return self._deliver("sendMessage", {"chat_id": chat_id}, text, keyboard, clear_markup=False)

    def edit(self, chat_id, message_id, text, keyboard=None):
        try:
            return self._deliver("editMessageText", {"chat_id": chat_id, "message_id": message_id}, text, keyboard,
                                 clear_markup=True)
        except TelegramError as exc:
            if "not modified" in str(exc).lower():
                return None
            raise

    def answer(self, callback_id, text=None):
        try:
            self.call("answerCallbackQuery", callback_query_id=callback_id, **({"text": text} if text else {}))
        except TelegramError:
            pass  # expired callbacks are harmless

    def delete(self, chat_id, message_id):
        try:
            self.call("deleteMessage", chat_id=chat_id, message_id=message_id)
        except TelegramError:
            pass

    def typing(self, chat_id):
        try:
            self.call("sendChatAction", chat_id=chat_id, action="typing")
        except TelegramError:
            pass

    def download(self, file_id, max_bytes):
        info = self.call("getFile", file_id=file_id)
        if info.get("file_size", 0) > max_bytes:
            raise TelegramError("File too large")
        r = self.http.get(f"{self.files}/{info['file_path']}", timeout=60)
        if r.status_code != 200 or len(r.content) > max_bytes:
            raise TelegramError("Download failed")
        return r.content

    def set_commands(self):
        self.call("setMyCommands", commands=[{"command": c, "description": d} for c, d in COMMANDS])

    def set_webhook(self, url, secret):
        self.call("setWebhook", url=url, secret_token=secret, allowed_updates=["message", "callback_query"],
                  drop_pending_updates=False)

    def delete_webhook(self):
        self.call("deleteWebhook")

    def get_updates(self, offset=None, wait=25):
        params = {"limit": 50, "timeout": wait, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", _t=wait + 10, **params)
