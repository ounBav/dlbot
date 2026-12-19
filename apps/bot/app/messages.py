"""All user-facing text lives here. English only in v1; keep keys stable for i18n later."""

import html

WELCOME = (
    "👋 <b>Welcome!</b>\n"
    "Send me a public link from TikTok, Douyin, YouTube or Facebook and I'll send the "
    "video or audio back to you.\n\n"
    "Use /help for details. Only download content you have the right to use: /terms"
)

HELP = (
    "<b>How to use this bot</b>\n"
    "1. Paste a public TikTok, Douyin, YouTube or Facebook video link.\n"
    "2. Choose 🎬 Video or 🎵 Audio.\n"
    "3. Wait for the file to arrive.\n\n"
    "<b>Commands</b>\n"
    "/start – welcome message\n"
    "/help – this guide\n"
    "/status – your usage today\n"
    "/cancel – cancel your active download\n"
    "/terms – acceptable use\n\n"
    "<b>Limits</b>\n"
    "Files up to 50 MB. Private or login-only videos are not supported."
)

UNKNOWN_TEXT = "🔗 Send me a TikTok, Douyin, YouTube or Facebook link. Type /help for help."
UNKNOWN_COMMAND = "❓ Unknown command. Type /help to see what I can do."
UNSUPPORTED = "❌ I can't read that link. I support public TikTok, Douyin, YouTube and Facebook videos."
BANNED = "🚫 Your access to this bot has been restricted. Contact the administrator."
EXPIRED = "⌛ This request has expired. Send the link again."
QUEUED = "⏳ Added to the queue…"
DOWNLOADING = "⬇️ Downloading…"
UPLOADING = "⬆️ Almost done, sending your file…"
RETRYING = "🔁 A temporary problem occurred. Retrying…"
DONE = "✅ Sent. Send another link anytime."
CANCELLED = "🛑 Cancelled."
CANCEL_REQUESTED = "🛑 Cancelling your active download…"
NO_ACTIVE_JOB = "There is no active download to cancel."
CACHED_CAPTION = "♻️ Sent from cache"
ADMIN_USAGE = "Usage: /admin stats | /admin ban <telegram_id> | /admin unban <telegram_id>"

# Mini App (apps/miniapp). Button labels are short: Telegram truncates long ones.
OPEN_APP = "📱 Open app"
MENU_BUTTON = "Download"


def from_miniapp(platform_label: str, fmt: str) -> str:
    kind = "🎵 Audio" if fmt == "audio" else "🎬 Video"
    return f"📱 {platform_label} link received from the app ({kind})."


# --- Mini App "TikTok profile" bulk jobs (app/batches.py): one progress message, edited in place ---

BULK_CANCEL_BUTTON = "🛑 Cancel"
BULK_CANCEL_REQUESTED = "🛑 Cancelling. Videos already sent stay in the chat."
BULK_NOT_RUNNING = "This bulk download has already finished."
REPORT_CHUNK = 3800   # Telegram caps a message at 4096 characters

_BULK_REASON = {
    "E-PRIVATE": "private or login only",
    "E-UNSUPPORTED": "can't be read",
    "E-TOOBIG": "over {limit} MB even at 360p",
}


def bulk_progress(username: str, total: int, batch: int, batches: int, done: int, failed: int,
                  resumed: bool = False) -> str:
    """Progress of a running bulk job, e.g. "Batch 7/50 · 63/500 done · 2 failed"."""
    noun = "video" if total == 1 else "videos"
    line = f"Batch {batch}/{batches} · {done}/{total} done"
    if failed:
        line += f" · {failed} failed"
    note = "\n🔄 The server restarted; continuing where it stopped." if resumed else ""
    return f"📥 Sending {total} TikTok {noun} from @{html.escape(username)}\n{line}{note}"


def bulk_finished(username: str, total: int, done: int, failed: int, cancelled: bool) -> str:
    who = html.escape(username)
    if cancelled:
        return f"🛑 Cancelled @{who}: {done}/{total} sent."
    tail = f" · {failed} not sent (list below)" if failed else ""
    return f"✅ Finished @{who}: {done}/{total} sent{tail}."


def bulk_report(failed: list[dict], limit_mb: int) -> list[str]:
    """Links that were not sent, grouped by reason, split to fit Telegram's message size.
    failed: [{"url", "status" ("failed" | "toobig"), "error_code"}]."""
    if not failed:
        return []
    lines = [f"⚠️ <b>{len(failed)} not sent.</b> Open them on TikTok:"]
    for it in failed:
        code = "E-TOOBIG" if it["status"] == "toobig" else (it.get("error_code") or "E-FAILED")
        reason = _BULK_REASON.get(code, "failed after retries").format(limit=limit_mb)
        lines.append(f"• {html.escape(it['url'])} ({reason})")
    chunks, current = [], ""
    for line in lines:
        if current and len(current) + len(line) + 1 > REPORT_CHUNK:
            chunks.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    chunks.append(current)
    return chunks


# Telegram "Menu" button (setMyCommands). Same wording as HELP. /admin is deliberately hidden.
BOT_COMMANDS = [
    ("start", "Welcome message"),
    ("help", "How to use this bot"),
    ("status", "Your usage today"),
    ("cancel", "Cancel your active download"),
    ("terms", "Acceptable use"),
]

ERROR_TEXT = {
    "E-UNSUPPORTED": "❌ I can't read that link. I support public TikTok, Douyin, YouTube and Facebook videos.",
    "E-PRIVATE": "🔒 This video is private or needs a login, so I can't download it.",
    "E-TOOBIG": "📦 That file is over {limit} MB. Try the 🎵 Audio option instead.",
    "E-FAILED": "⚠️ Something went wrong on my side. Please try again later.",
    # The platform refused this server (Douyin without a fresh session cookie). Not retried.
    "E-BLOCKED": "🚧 The site is refusing our server right now, so I can't download this video. Please try again later.",
}


def downloading_info(title: str, creator: str, platform_label: str, duration_s: int) -> str:
    """Chat status while downloading, once the metadata is known (worker.INFO_PLATFORMS)."""
    lines = ["⬇️ Downloading…"]
    if title:
        lines.append(f"<b>{html.escape(title[:200])}</b>")
    meta = [platform_label]
    if creator:
        meta.append(html.escape(creator[:100]))
    if duration_s > 0:
        minutes, seconds = divmod(duration_s, 60)
        meta.append(f"{minutes}:{seconds:02d}")
    lines.append(" · ".join(meta))
    return "\n".join(lines)


def choose_format(platform_label: str) -> str:
    return f"✅ {platform_label} link detected.\nChoose a format:"


def rate_limited(retry_after: int) -> str:
    if retry_after > 3600:
        return "⏱ You've reached today's limit. Please try again tomorrow."
    return f"⏱ Slow down a little. Try again in {retry_after} seconds."


def error(code: str, ref: str, limit_mb: int) -> str:
    text = ERROR_TEXT.get(code, ERROR_TEXT["E-FAILED"]).format(limit=limit_mb)
    return f"{text}\nRef: {ref}"


def terms(url: str) -> str:
    link = html.escape(url) if url else "not configured yet"
    return (
        "📜 <b>Terms of use</b>\n"
        "Download only content you have the right to use. Respect creators' "
        "copyright and each platform's terms.\n"
        f"Full terms: {link}"
    )


def status(used_today: int, limit_per_day: int) -> str:
    """/status. limit_per_day 0 = DAILY_DOWNLOAD_LIMIT off (unlimited)."""
    if limit_per_day <= 0:
        return f"📊 Requests today: {used_today}\nNo daily limit."
    remaining = max(limit_per_day - used_today, 0)
    return f"📊 Requests today: {used_today}/{limit_per_day}\nRemaining: {remaining}"


def caption(title: str, platform_label: str, duration_s: int) -> str:
    minutes, seconds = divmod(max(duration_s, 0), 60)
    return f"<b>{html.escape(title[:200])}</b>\n{platform_label} · {minutes}:{seconds:02d}"


def admin_stats(stats: dict) -> str:
    return (
        "📈 <b>Last 24 hours</b>\n"
        f"Requests: {stats['total']}\n"
        f"Done: {stats['done']}\n"
        f"Failed: {stats['failed']}\n"
        f"Unique users: {stats['users']}"
    )


def admin_done(action: str, target: int) -> str:
    return f"✅ User {target} {'banned' if action == 'ban' else 'unbanned'}."
