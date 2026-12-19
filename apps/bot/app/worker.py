"""In-process download workers: dequeue jobs, download, upload to Telegram, clean up.

Runs as daemon threads inside the web process (started by app/main.py), because the job queue is
an in-memory singleton (app/store.py) that only this process can see.
Each job downloads into its own folder under TEMP_DIR; the folder is removed in `finally`.
Exception: Mini App "save to device" jobs hand the folder to a short-lived download link
(store.put_file); the janitor thread deletes it when the link expires (FILE_TTL_MIN).

Bulk-job videos (job["bulk_id"], app/batches.py) report their final state with batches.item_final
and never message the chat themselves: the job keeps one progress message and sends one report of
the links that were not sent. A bulk video over MAX_UPLOAD_MB is retried at the next lower quality
(720 → 480 → 360) before it counts as "too big".
"""

import logging
import os
import re
import secrets
import shutil
import tempfile
import threading
import time

import httpx

from . import batches, messages, store
from .config import get_settings
from .downloader import QUALITY_LADDER, DownloadError, download
from .jobs import cache_key
from .tg import TelegramClient, TelegramError
from .url_utils import PLATFORM_LABELS, url_hash

log = logging.getLogger("worker")


def process(job: dict, tg: TelegramClient) -> None:
    s = get_settings()
    token, fmt, db_id = job["token"], job["fmt"], job["db_id"]
    chat_id = job["chat_id"]
    quality, to_device = job.get("quality"), job.get("delivery") == "device"
    extra = {"req_id": db_id, "user_id": job["user_id"], "platform": job["platform"]}
    started = time.monotonic()

    os.makedirs(s.temp_dir, exist_ok=True)
    workdir = tempfile.mkdtemp(prefix="job-", dir=s.temp_dir)
    keep_workdir = False
    try:
        if store.is_cancelled(token):
            _finish_cancelled(job, tg)
            return

        _progress(db_id, stage="downloading", progress=0)
        _edit(tg, job, messages.DOWNLOADING, safe=False)
        result = download(
            job["url"], fmt, workdir, s.max_upload_mb * 1024 * 1024,
            quality=quality, max_duration=s.max_duration_sec,
            on_progress=lambda stage, frac: _progress(
                db_id, stage=stage, **({} if frac is None else {"progress": f"{frac:.3f}"})),
            is_cancelled=lambda: store.is_cancelled(token),
            on_info=lambda info: _show_info(tg, job, info),
        )

        if store.is_cancelled(token):  # cancel requested during download
            _finish_cancelled(job, tg)
            return

        if to_device:
            keep_workdir = _publish_file(job, result, workdir)
        else:
            _progress(db_id, stage="uploading", title=result.title)
            _edit(tg, job, messages.UPLOADING, safe=False)
            caption = messages.caption(result.title, PLATFORM_LABELS[job["platform"]], result.duration)
            file_id = tg.send_file(chat_id, fmt, result.path, caption)
            store.cache_set(url_hash(job["url"]), cache_key(fmt, quality), file_id)

        store.finish_request(db_id, "done", file_size=result.size, title=result.title,
                          duration_ms=int((time.monotonic() - started) * 1000))
        _progress(db_id, stage="done")
        _edit(tg, job, messages.DONE, safe=False)
        _bulk_final(job, "done")
        log.info("job done", extra=extra)

    except DownloadError as exc:
        if exc.code == "E-CANCELLED":
            _finish_cancelled(job, tg)
            return
        if exc.code == "E-FAILED" and _retry(job, tg, extra, exc.code):
            return
        _fail(job, exc.code, tg, extra, detail=str(exc))

    except TelegramError as exc:
        if _too_big(exc):
            _fail(job, "E-TOOBIG", tg, extra, detail=str(exc))
        elif _transient(exc) and _retry(job, tg, extra, "E-FAILED"):
            return
        else:
            _fail(job, "E-FAILED", tg, extra, detail=str(exc))

    except httpx.HTTPError as exc:   # network trouble while talking to Telegram
        if not _retry(job, tg, extra, "E-NETWORK"):
            _fail(job, "E-FAILED", tg, extra, detail=str(exc))

    except Exception as exc:
        log.exception("unexpected worker error", extra=extra)
        _fail(job, "E-FAILED", tg, extra, detail=str(exc))

    finally:
        if not keep_workdir:
            shutil.rmtree(workdir, ignore_errors=True)  # media is never kept (NFR-07)


def _too_big(exc: TelegramError) -> bool:
    """Telegram refused the upload for its size (HTTP 413 "Request Entity Too Large"). Matched on
    the error code; the text is only a fallback when Telegram sent no JSON body (no code).
    Never match a bare "too": a 429 says "Too Many Requests"."""
    if exc.code is not None:
        return exc.code == 413
    text = str(exc).lower()
    return "413" in text or "too large" in text


def _transient(exc: TelegramError) -> bool:
    """Worth another attempt: flood control left after the client's own waits, or a server error."""
    return exc.code is None or exc.code == 429 or exc.code >= 500


def _retry(job: dict, tg: TelegramClient, extra: dict, code: str) -> bool:
    """Re-enqueue with backoff while attempts are left (MAX_JOB_ATTEMPTS, 3 = two retries)."""
    s = get_settings()
    if job.get("attempt", 1) >= s.max_job_attempts:
        return False
    job["attempt"] = job.get("attempt", 1) + 1
    log.warning("retrying job", extra={**extra, "code": code})
    _progress(job["db_id"], stage="retrying")
    _edit(tg, job, messages.RETRYING)
    time.sleep(2 * job["attempt"])
    store.enqueue(job)
    return True


def lower_quality(quality: int | None) -> int | None:
    """Next rung down the ladder for a file that was too big. None (default format, <=720p) -> 480."""
    lower = [q for q in QUALITY_LADDER if q < (quality or 720)]
    return max(lower) if lower else None


def _bulk_final(job: dict, status: str, code: str | None = None) -> None:
    if not job.get("bulk_id"):
        return
    try:
        batches.item_final(job["bulk_id"], job["bulk_idx"], job["token"], status, code)
    except Exception:
        log.exception("could not report bulk item", extra={"req_id": job["db_id"]})


_UNSAFE_NAME = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]+')


def display_name(title: str, path: str) -> str:
    """File name the user sees when saving: the title, made safe for every OS, plus the real ext."""
    ext = os.path.splitext(path)[1].lower() or ".bin"
    stem = re.sub(r"\s+", " ", _UNSAFE_NAME.sub(" ", title or "")).strip(" .")
    return (stem[:80].rstrip(" .") or "video") + ext


def _publish_file(job: dict, result, workdir: str) -> bool:
    """Keep the file behind an unguessable link for FILE_TTL_MIN. Returns True (keep the folder)."""
    s = get_settings()
    file_token = secrets.token_urlsafe(32)
    name = display_name(result.title, result.path)
    expires = store.put_file(file_token, {
        "path": result.path, "dir": workdir, "name": name, "size": result.size,
        "user_id": job["user_id"], "db_id": job["db_id"],
    }, s.file_ttl_min * 60)
    _progress(job["db_id"], title=result.title, file_token=file_token, file_name=name,
              file_size=result.size, expires_at=int(expires))
    return True


# Platforms whose chat status message shows the video's metadata once yt-dlp has read it.
# Douyin only for now: the other platforms keep their existing wording.
INFO_PLATFORMS = {"douyin"}


def _show_info(tg: TelegramClient, job: dict, info: dict) -> None:
    """Metadata is known, the media download is starting: record the title, and for INFO_PLATFORMS
    show title/creator/duration in the chat status message. Best effort (never fails the job)."""
    title = info.get("title")
    if isinstance(title, str) and title:
        _progress(job["db_id"], title=title[:200])
    if job["platform"] not in INFO_PLATFORMS:
        return
    creator = info.get("channel") or info.get("uploader") or ""
    _edit(tg, job, messages.downloading_info(
        title or "", creator if isinstance(creator, str) else "",
        PLATFORM_LABELS[job["platform"]], int(info.get("duration") or 0)))


def _progress(db_id: str, **fields) -> None:
    """Best effort: the Mini App's live view must never break a job."""
    try:
        store.set_progress(db_id, **fields)
    except Exception:
        log.warning("could not record job progress", extra={"req_id": db_id})


def _edit(tg: TelegramClient, job: dict, text: str, safe: bool = True) -> None:
    """Edit the chat status message. Device-delivery jobs have none. safe=False lets errors raise."""
    if job.get("message_id") is None:
        return
    try:
        tg.edit_message(job["chat_id"], job["message_id"], text)
    except TelegramError:
        if not safe:
            raise
        log.warning("could not edit status message")


def _finish_cancelled(job: dict, tg: TelegramClient) -> None:
    store.finish_request(job["db_id"], "cancelled")
    _progress(job["db_id"], stage="cancelled")
    _edit(tg, job, messages.CANCELLED)
    _bulk_final(job, "cancelled")


def _fail(job: dict, code: str, tg: TelegramClient, extra: dict, detail: str = "") -> None:
    s = get_settings()
    if job.get("bulk_id") and code == "E-TOOBIG" and job["fmt"] == "video":
        lower = lower_quality(job.get("quality"))
        if lower is not None:   # over the upload limit: same video, smaller rendition
            log.warning("bulk item too big, trying lower quality", extra={**extra, "code": f"q={lower}"})
            job.update(quality=lower, attempt=1)
            _progress(job["db_id"], stage="retrying", quality=lower)
            store.enqueue(job)
            return
    log.error("job failed", extra={**extra, "code": code})
    if detail:
        log.error("failure detail: %s", detail[:500], extra=extra)
    store.finish_request(job["db_id"], "failed", error_code=code)
    _progress(job["db_id"], stage="failed", error_code=code)
    if job.get("bulk_id"):   # reported once, in the job's final report (no message per video)
        _bulk_final(job, "toobig" if code == "E-TOOBIG" else "failed", code)
        return
    _edit(tg, job, messages.error(code, ref=job["db_id"][:8], limit_mb=s.max_upload_mb))


def _safe_process(job: dict, tg: TelegramClient) -> None:
    try:
        process(job, tg)
    except Exception:
        log.exception("job crashed outside handler")
        _bulk_final(job, "failed", "E-FAILED")   # never leave a bulk batch waiting on it


def clean_temp_dir() -> None:
    """Remove job folders and Douyin cookie copies left behind by a crash or a hard restart."""
    root = get_settings().temp_dir
    os.makedirs(root, exist_ok=True)
    for name in os.listdir(root):
        path = os.path.join(root, name)
        if name.startswith("job-"):
            shutil.rmtree(path, ignore_errors=True)
        elif name.startswith("ck-") and os.path.isfile(path):   # Douyin cookie copies (downloader)
            os.remove(path)


def sweep_files() -> int:
    """Delete Mini App files whose download link expired. Returns how many were removed."""
    expired = store.pop_expired_files()
    for meta in expired:
        shutil.rmtree(meta["dir"], ignore_errors=True)
    return len(expired)


class WorkerPool:
    """N threads pulling jobs from the in-memory queue."""

    def __init__(self, tg: TelegramClient, concurrency: int):
        self.tg = tg
        self.concurrency = max(1, concurrency)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        clean_temp_dir()
        for i in range(self.concurrency):
            t = threading.Thread(target=self._loop, name=f"worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)
        for target, name in ((self._janitor, "janitor"), (self._dispatcher, "batch-dispatcher")):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)
        log.info("workers started", extra={"code": f"concurrency={self.concurrency}"})

    def _loop(self) -> None:
        while not self._stop.is_set():
            store.heartbeat()
            job = store.dequeue(timeout=1)
            if job:
                _safe_process(job, self.tg)

    def _janitor(self) -> None:
        while not self._stop.wait(30):
            try:
                if sweep_files():
                    log.info("expired files removed")
            except Exception:
                log.exception("file sweep failed")

    def _dispatcher(self) -> None:
        """Advance TikTok profile bulk jobs: batch by batch, BATCH_CONCURRENCY videos at a time."""
        while not self._stop.wait(1):
            batches.tick(self.tg)   # never raises: errors are logged per batch

    def alive(self) -> bool:
        return bool(self._threads) and all(t.is_alive() for t in self._threads)

    def stop(self, timeout: float = 30) -> None:
        """Stop taking new jobs and wait (bounded) for in-flight ones."""
        log.info("workers stopping")
        self._stop.set()
        deadline = time.monotonic() + timeout
        for t in self._threads:
            t.join(max(0.0, deadline - time.monotonic()))
