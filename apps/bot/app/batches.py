"""TikTok profile bulk jobs (Mini App): send up to PROFILE_MAX_SEND videos, batch by batch.

One user selection = one bulk *job*. The job is split into *batches* of BATCH_SIZE videos (default
10) processed strictly in order: batch N+1 starts only when every video of batch N is final
(done, failed, too big or cancelled). Inside the current batch at most BATCH_CONCURRENCY videos are
in the shared worker queue at once, so other users' downloads interleave and RAM/disk stay bounded
by WORKER_CONCURRENCY.

    API send ──▶ create() ── progress message (one, edited) + job row (app/jobstore.py)
    dispatcher thread (app/worker.py, every 1 s) ──▶ tick()
        ├── advance batch_start past finished batches
        ├── start pending videos of the current batch (jobs.submit → worker queue)
        ├── edit the progress message (at most every BULK_PROGRESS_EDIT_SEC, always on a new batch)
        └── all final ──▶ final edit + one report of the links that were not sent
    worker (retries, quality fallback, cleanup) ──▶ item_final() when a video is final

Video states: pending → running → done | failed | toobig | cancelled.
State is in memory (this module) and written through to the job store. After a restart, resume()
reloads running jobs: videos that were "running" go back to "pending" and the job continues from
its current batch (a video that was sent just before the crash may be sent twice).
"""

import logging
import math
import secrets
import threading
import time

from . import jobs, jobstore, messages, store
from .config import get_settings
from .tg import TelegramClient, TelegramError

log = logging.getLogger("batches")

PENDING, RUNNING = "pending", "running"
FINAL = frozenset({"done", "failed", "toobig", "cancelled"})
NOT_SENT = frozenset({"failed", "toobig"})
KEEP_FINISHED_SEC = 2 * 3600   # finished jobs stay readable in memory this long (Mini App view)
CALLBACK_PREFIX = "bk|x|"      # inline Cancel button: bk|x|<job id>

_lock = threading.RLock()
_jobs: dict[str, dict] = {}
_db = jobstore.MemoryJobStore()


def configure(backend) -> None:
    """Use this job store (app/main.py at startup). Forgets jobs held in memory."""
    global _db
    with _lock:
        _db = backend
        _jobs.clear()


def reset() -> None:
    """Tests: empty memory store, no jobs."""
    configure(jobstore.MemoryJobStore())


def durable() -> bool:
    return bool(getattr(_db, "durable", False))


def _persist(method: str, *args, **kwargs) -> None:
    """Best-effort write-through. A database error never stops the job (it only weakens resume)."""
    try:
        getattr(_db, method)(*args, **kwargs)
    except Exception:
        log.exception("bulk job state not saved", extra={"code": "E-DB"})


def new_id() -> str:
    return secrets.token_urlsafe(12)   # 16 chars: fits callback_data with the prefix


def cancel_keyboard(job_id: str) -> dict:
    return {"inline_keyboard": [[{"text": messages.BULK_CANCEL_BUTTON,
                                  "callback_data": f"{CALLBACK_PREFIX}{job_id}"}]]}


# --------------------------------------------------------------------------- counting / views

def _counts(job: dict) -> dict:
    counts = {"pending": 0, "running": 0, "done": 0, "failed": 0, "toobig": 0, "cancelled": 0}
    for it in job["items"]:
        counts[it["status"]] = counts.get(it["status"], 0) + 1
    return counts


def _batch_numbers(job: dict) -> tuple[int, int]:
    size, total = job["batch_size"], len(job["items"])
    batches = max(1, math.ceil(total / size))
    return min(job["batch_start"] // size + 1, batches), batches


def progress_text(job: dict) -> str:
    c = _counts(job)
    batch, batches = _batch_numbers(job)
    return messages.bulk_progress(job["username"], len(job["items"]), batch, batches,
                                  c["done"], c["failed"] + c["toobig"], resumed=job.get("_resumed", False))


def _view(job: dict, full: bool) -> dict:
    c = _counts(job)
    batch, batches = _batch_numbers(job)
    items = []
    for it in job["items"]:
        row = {"video_id": it["video_id"], "status": it["status"], "error_code": it.get("error_code")}
        if full:
            row.update(url=it["url"], title=it.get("title") or "", thumbnail=it.get("thumbnail"),
                       duration=it.get("duration"))
        items.append(row)
    return {
        "id": job["id"],
        "username": job["username"],
        "state": job["state"],                                   # running | done | cancelled
        "cancelling": job["cancelled"] and job["state"] == "running",
        "total": len(job["items"]),
        "batch_size": job["batch_size"],
        "batches": batches,
        "batch": batch,                                          # current batch, 1-based
        "done": c["done"],
        "failed": c["failed"] + c["toobig"],
        "toobig": c["toobig"],
        "cancelled": c["cancelled"],
        "pending": c["pending"],
        "running": c["running"],
        "items": items,
    }


# --------------------------------------------------------------------------- create / resume

# "Never edited" for the progress-edit throttle. Not 0.0: time.monotonic() counts from boot, so
# on a machine up for less than BULK_PROGRESS_EDIT_SEC the first edit would be throttled away.
NEVER_EDITED = float("-inf")


def create(job_id: str, user_id: int, username: str, videos: list[dict], status_message_id: int | None) -> dict:
    """Register a new bulk job (nothing queued yet; the next tick() starts it). Returns the job."""
    s = get_settings()
    job = {
        "id": job_id, "user_id": user_id, "username": username, "state": "running", "cancelled": False,
        "batch_size": max(1, s.batch_size), "concurrency": max(1, s.batch_concurrency),
        "batch_start": 0, "status_message_id": status_message_id,
        "created_at": time.time(), "finished_at": None,
        "items": [{"idx": i, "video_id": v["id"], "url": v["url"], "title": (v.get("title") or "")[:200],
                   "thumbnail": v.get("thumbnail"), "duration": v.get("duration"),
                   "status": PENDING, "error_code": None}
                  for i, v in enumerate(videos)],
    }
    _persist("insert", job)
    job.update(_last_edit=NEVER_EDITED, _dirty=True, _resumed=False)
    with _lock:
        _jobs[job_id] = job
    return job


def resume() -> int:
    """Startup: reload running jobs from the job store. Returns how many were resumed."""
    try:
        rows = _db.load_running()
    except Exception:
        log.exception("could not load bulk jobs to resume", extra={"code": "E-DB"})
        return 0
    for job in rows:
        for it in job["items"]:
            if it["status"] == RUNNING:          # its worker job died with the old process
                it["status"] = PENDING
            if job["cancelled"] and it["status"] == PENDING:
                it["status"] = "cancelled"
        _persist("move_status", job["id"], RUNNING, PENDING)
        if job["cancelled"]:
            _persist("move_status", job["id"], PENDING, "cancelled")
        job.update(_last_edit=NEVER_EDITED, _dirty=True, _resumed=True)
        with _lock:
            _jobs[job["id"]] = job
        log.info("bulk job resumed", extra={"user_id": job["user_id"], "platform": "tiktok",
                                             "code": f"at={job['batch_start']}/{len(job['items'])}"})
    return len(rows)


# --------------------------------------------------------------------------- dispatcher

def tick(tg: TelegramClient) -> int:
    """Dispatcher step for every running job. Returns how many videos were started."""
    with _lock:
        ids = [k for k, j in _jobs.items() if j["state"] == "running"]
        _forget_finished()
    started = 0
    for job_id in ids:
        try:
            started += _step(tg, job_id)
        except Exception:
            log.exception("bulk dispatch failed")
    return started


def _forget_finished() -> None:
    cutoff = time.time() - KEEP_FINISHED_SEC
    for k in [k for k, j in _jobs.items() if j.get("finished_at") and j["finished_at"] < cutoff]:
        del _jobs[k]


def _step(tg: TelegramClient, job_id: str) -> int:
    with _lock:
        job = _jobs.get(job_id)
        if job is None or job["state"] != "running":
            return 0
        items, size = job["items"], job["batch_size"]
        advanced = False
        while job["batch_start"] < len(items) and all(
                it["status"] in FINAL for it in items[job["batch_start"]:job["batch_start"] + size]):
            job["batch_start"] += size
            advanced = True
        finished = all(it["status"] in FINAL for it in items)
        to_start: list[dict] = []
        if not finished and not job["cancelled"]:
            batch = items[job["batch_start"]:job["batch_start"] + size]
            free = job["concurrency"] - sum(1 for it in batch if it["status"] == RUNNING)
            for it in batch:
                if len(to_start) >= free:
                    break
                if it["status"] == PENDING:
                    it.update(status=RUNNING, token=secrets.token_urlsafe(8))
                    to_start.append(dict(it))
        user_id, batch_start = job["user_id"], job["batch_start"]

    if advanced:
        _persist("save_job", job_id, batch_start=batch_start)
    for it in to_start:
        _start(tg, job_id, user_id, it)
    if finished:
        _finish(tg, job_id)
    else:
        _maybe_edit(tg, job_id, force=advanced)
    return len(to_start)


def _start(tg: TelegramClient, job_id: str, user_id: int, it: dict) -> None:
    # Saved as running before the worker can see it, so the final status always lands last.
    _persist("save_item", job_id, it["idx"], status=RUNNING)
    try:
        db_id = jobs.submit(tg, token=it["token"], user_id=user_id, chat_id=user_id, message_id=None,
                            url=it["url"], platform="tiktok", fmt="video", source="profile",
                            delivery="chat", title=it["title"] or None,
                            bulk={"bulk_id": job_id, "bulk_idx": it["idx"]})
    except TelegramError:   # cached file_id could not be re-sent
        log.warning("bulk item failed", extra={"user_id": user_id, "platform": "tiktok"})
        item_final(job_id, it["idx"], it["token"], "failed", "E-FAILED")
        return
    if db_id is None:       # served from the file_id cache, already in the chat
        item_final(job_id, it["idx"], it["token"], "done")


def item_final(job_id: str, idx: int, token: str, status: str, error_code: str | None = None) -> bool:
    """Worker callback: a video of a bulk job reached a final state. Ignores stale reports."""
    assert status in FINAL
    with _lock:
        job = _jobs.get(job_id)
        if job is None or not 0 <= idx < len(job["items"]):
            return False
        it = job["items"][idx]
        if it.get("token") != token or it["status"] in FINAL:
            return False
        it.update(status=status, error_code=error_code)
        job["_dirty"] = True
    _persist("save_item", job_id, idx, status=status, error_code=error_code)
    return True


def _maybe_edit(tg: TelegramClient, job_id: str, force: bool = False) -> None:
    s = get_settings()
    with _lock:
        job = _jobs.get(job_id)
        if job is None or job.get("status_message_id") is None:
            return
        now = time.monotonic()
        if not force and (not job["_dirty"] or now - job["_last_edit"] < s.bulk_progress_edit_sec):
            return
        job.update(_dirty=False, _last_edit=now)
        text, chat_id, msg_id = progress_text(job), job["user_id"], job["status_message_id"]
        keyboard = None if job["cancelled"] else cancel_keyboard(job_id)
    try:
        tg.edit_message(chat_id, msg_id, text, reply_markup=keyboard)
    except TelegramError:
        log.warning("could not edit bulk progress", extra={"user_id": chat_id})


def _finish(tg: TelegramClient, job_id: str) -> None:
    s = get_settings()
    with _lock:
        job = _jobs.get(job_id)
        if job is None or job["state"] != "running":
            return
        job["state"] = "cancelled" if job["cancelled"] else "done"
        job["finished_at"] = time.time()
        c = _counts(job)
        not_sent = [it for it in job["items"] if it["status"] in NOT_SENT]
        state, chat_id, msg_id = job["state"], job["user_id"], job.get("status_message_id")
        text = messages.bulk_finished(job["username"], len(job["items"]), c["done"],
                                      c["failed"] + c["toobig"], cancelled=job["cancelled"])
    _persist("save_job", job_id, state=state, finished_at=job["finished_at"])
    try:
        if msg_id is not None:
            tg.edit_message(chat_id, msg_id, text)   # no keyboard: nothing left to cancel
        for chunk in messages.bulk_report(not_sent, s.max_upload_mb):
            tg.send_message(chat_id, chunk)
    except TelegramError:
        log.warning("could not send bulk report", extra={"user_id": chat_id})
    log.info("bulk job finished", extra={"user_id": chat_id, "platform": "tiktok",
                                         "code": f"{state} done={c['done']} not_sent={len(not_sent)}"})


# --------------------------------------------------------------------------- user actions

def view(job_id: str, user_id: int, full: bool = True) -> dict | None:
    """The job as the Mini App sees it, or None if unknown or not this user's."""
    with _lock:
        job = _jobs.get(job_id)
        if job is not None:
            return _view(job, full) if job["user_id"] == user_id else None
    try:   # finished before a restart: still readable from the job store for KEEP_FINISHED_SEC
        job = _db.load(job_id)
    except Exception:
        log.exception("could not load bulk job", extra={"code": "E-DB"})
        return None
    return _view(job, full) if job and job["user_id"] == user_id else None


def cancel(job_id: str, user_id: int) -> dict | None:
    """Stop the job: pending videos are dropped (their daily quota is given back), running ones get
    the normal cancel flag and stop before upload. The next tick() finishes the job."""
    with _lock:
        job = _jobs.get(job_id)
        if job is None or job["user_id"] != user_id:
            return None
        refund = 0
        if job["state"] == "running" and not job["cancelled"]:
            job["cancelled"] = True
            job["_dirty"] = True
            for it in job["items"]:
                if it["status"] == PENDING:
                    it["status"] = "cancelled"
                    refund += 1
                elif it["status"] == RUNNING and it.get("token"):
                    store.mark_cancel(it["token"])
            changed = True
        else:
            changed = False
        data = _view(job, full=False)
    if changed:
        _persist("save_job", job_id, cancelled=True)
        _persist("move_status", job_id, PENDING, "cancelled")
        log.info("bulk job cancelled", extra={"user_id": user_id, "platform": "tiktok"})
    if refund:
        store.release_daily(user_id, refund)
    return data


def active_for(user_id: int) -> str | None:
    """The user's running bulk job, if any (one at a time per user)."""
    with _lock:
        for job_id, job in _jobs.items():
            if job["user_id"] == user_id and job["state"] == "running":
                return job_id
    return None
