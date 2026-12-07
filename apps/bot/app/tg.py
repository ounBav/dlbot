"""Thin Telegram Bot API client. All calls go through `call`, which unwraps errors.

Sends to a chat (messages, files, edits) are throttled: at most one per `min_interval` seconds per
chat, so a bulk job never trips Telegram's flood control. If Telegram still answers 429, the call
waits out `retry_after` (up to `max_retry_after`) and tries again, at most SEND_ATTEMPTS times.
A thread that must stay responsive (the poller: every user's updates wait behind it) lowers that
cap for itself with limit_waits_for_current_thread(); longer flood waits then fail fast there.
"""

import os
import threading
import time

import httpx

SEND_ATTEMPTS = 3
_THROTTLED = frozenset({"sendMessage", "sendVideo", "sendAudio", "sendDocument", "editMessageText"})


class TelegramError(Exception):
    """Telegram answered `ok: false`. `code` is Telegram's error_code (e.g. 401, 409, 429)."""

    def __init__(self, description: str, code: int | None = None, retry_after: int | None = None):
        super().__init__(description)
        self.code = code
        self.retry_after = retry_after


class TelegramClient:
    def __init__(self, token: str, min_interval: float = 0.0, max_retry_after: int = 60, sleep=time.sleep):
        self.base = f"https://api.telegram.org/bot{token}"
        self.http = httpx.Client(timeout=httpx.Timeout(120.0))
        self.min_interval = min_interval
        self.max_retry_after = max_retry_after
        self._sleep = sleep
        self._gate = threading.Lock()
        self._next_slot: dict[int, float] = {}   # chat_id -> monotonic time of its next free slot
        self._local = threading.local()          # per-thread override of max_retry_after

    def limit_waits_for_current_thread(self, max_retry_after: int) -> None:
        """Cap 429 waits for calls made from the calling thread only (see module docstring)."""
        self._local.max_retry_after = max_retry_after

    def _wait_turn(self, chat_id) -> None:
        """Reserve the chat's next send slot, then sleep until it. Threads queue up fairly."""
        if not self.min_interval or chat_id is None:
            return
        with self._gate:
            now = time.monotonic()
            slot = max(now, self._next_slot.get(chat_id, 0.0))
            self._next_slot[chat_id] = slot + self.min_interval
            if len(self._next_slot) > 5000:   # bound memory: forget chats whose slot passed
                self._next_slot = {k: v for k, v in self._next_slot.items() if v > now}
        if slot > now:
            self._sleep(slot - now)

    def _send(self, method: str, chat_id, post):
        """post() -> httpx.Response. Throttled per chat; 429 retry_after honoured."""
        for attempt in range(1, SEND_ATTEMPTS + 1):
            if method in _THROTTLED:
                self._wait_turn(chat_id)
            try:
                return self._unwrap(post())
            except TelegramError as exc:
                wait = exc.retry_after or 0
                cap = getattr(self._local, "max_retry_after", self.max_retry_after)
                if exc.code != 429 or attempt == SEND_ATTEMPTS or not 0 < wait <= cap:
                    raise
                self._sleep(wait + 0.5)

    def _unwrap(self, resp: httpx.Response):
        try:
            data = resp.json()
        except ValueError:
            raise TelegramError(f"HTTP {resp.status_code}")
        if not data.get("ok"):
            raise TelegramError(data.get("description", "unknown error"), code=data.get("error_code"),
                                retry_after=(data.get("parameters") or {}).get("retry_after"))
        return data["result"]

    def call(self, method: str, **params):
        return self._send(method, params.get("chat_id"),
                          lambda: self.http.post(f"{self.base}/{method}", json=params))

    # --- long polling (app/poller.py) ---

    def delete_webhook(self) -> None:
        """getUpdates is refused (409) while a webhook is set. Pending updates are kept."""
        self.call("deleteWebhook", drop_pending_updates=False)

    def get_updates(self, offset: int | None, timeout: int, allowed_updates: list[str]) -> list[dict]:
        params = {"timeout": timeout, "allowed_updates": allowed_updates}
        if offset is not None:
            params["offset"] = offset
        # The HTTP read timeout must outlast Telegram's long-poll hold time.
        resp = self.http.post(f"{self.base}/getUpdates", json=params, timeout=timeout + 15)
        return self._unwrap(resp)

    def send_message(self, chat_id: int, text: str, reply_markup: dict | None = None):
        params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if reply_markup:
            params["reply_markup"] = reply_markup
        return self.call("sendMessage", **params)

    def edit_message(self, chat_id: int, message_id: int, text: str, reply_markup: dict | None = None) -> None:
        """Edit a bot message. reply_markup None removes the inline keyboard."""
        params = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML",
                  "disable_web_page_preview": True}
        if reply_markup:
            params["reply_markup"] = reply_markup
        try:
            self.call("editMessageText", **params)
        except TelegramError as exc:
            if "not modified" not in str(exc):
                raise

    def set_commands(self, commands: list[tuple[str, str]],
                     web_app_url: str = "", web_app_label: str = "") -> None:
        """Register the command menu for private chats. With web_app_url, the Menu button opens the Mini App."""
        self.call(
            "setMyCommands",
            commands=[{"command": c, "description": d} for c, d in commands],
            scope={"type": "all_private_chats"},
        )
        if web_app_url:
            button = {"type": "web_app", "text": web_app_label, "web_app": {"url": web_app_url}}
        else:
            button = {"type": "commands"}
        self.call("setChatMenuButton", menu_button=button)

    def answer_callback(self, callback_id: str, text: str | None = None) -> None:
        params = {"callback_query_id": callback_id}
        if text:
            params["text"] = text
        self.call("answerCallbackQuery", **params)

    def send_cached(self, chat_id: int, fmt: str, file_id: str, caption: str) -> None:
        method, field = ("sendAudio", "audio") if fmt == "audio" else ("sendVideo", "video")
        self.call(method, chat_id=chat_id, caption=caption, parse_mode="HTML", **{field: file_id})

    def send_file(self, chat_id: int, fmt: str, path: str, caption: str) -> str:
        """Upload a local file. Returns the Telegram file_id for later reuse."""
        if fmt == "audio":
            method, field, mime = "sendAudio", "audio", "audio/mpeg"
            data = {"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML"}
        else:
            method, field, mime = "sendVideo", "video", "video/mp4"
            data = {"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML",
                    "supports_streaming": "true"}
        def post():   # reopened on every attempt: a 429 retry must upload from the start
            with open(path, "rb") as fh:
                return self.http.post(f"{self.base}/{method}", data=data,
                                      files={field: (os.path.basename(path), fh, mime)})
        result = self._send(method, chat_id, post)
        return result[field]["file_id"]
