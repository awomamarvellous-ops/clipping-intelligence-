"""Minimal Telegram Bot API client (plain HTTPS via httpx). Bot token never leaves the server."""
import logging

log = logging.getLogger("tg")

COMMANDS = [
    ("start", "Open the studio"), ("projects", "View your projects"), ("newproject", "Create a project"),
    ("addvideo", "Add YouTube links"), ("analyze", "Analyse videos"), ("history", "Previous results"),
    ("settings", "Preferences"), ("help", "How it works"),
]


class TelegramError(Exception):
    pass


class Telegram:
    def __init__(self, token: str, http=None):
        if http is None:
            import httpx
            http = httpx
        self.http, self.api = http, f"https://api.telegram.org/bot{token}"
        self.files = f"https://api.telegram.org/file/bot{token}"

    def call(self, method, _t=40, **params):
        r = self.http.post(f"{self.api}/{method}", json=params, timeout=_t)
        data = r.json()
        if not data.get("ok"):
            raise TelegramError(data.get("description", "Telegram error"))
        return data["result"]

    @staticmethod
    def _markup(keyboard):
        return {"inline_keyboard": keyboard} if keyboard else {"inline_keyboard": []}

    def send(self, chat_id, text, keyboard=None):
        return self.call("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                         reply_markup=self._markup(keyboard), link_preview_options={"is_disabled": True})

    def edit(self, chat_id, message_id, text, keyboard=None):
        try:
            return self.call("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                             parse_mode="HTML", reply_markup=self._markup(keyboard),
                             link_preview_options={"is_disabled": True})
        except TelegramError as exc:
            if "not modified" in str(exc):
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
