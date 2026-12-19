"""Bulk job queue (app/batches.py): batches in order, bounded concurrency, one edited progress
message, final report, cancel, one job per user, restart resume, and the worker side (retries,
quality fallback for files over the upload limit, temp cleanup)."""

import os
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import api, batches, handlers, jobstore, messages, profiles, store, worker
from app.config import Settings
from app.downloader import DownloadError, DownloadResult
from app.tg import TelegramError

from .test_profiles import FakeTg, entry
from .test_webapp_auth import TOKEN, make_init_data

USER_ID = 42
OTHER_ID = 43


def settings(**kw):
    base = dict(_env_file=None, bot_token=TOKEN, profile_max_videos=500, profile_max_send=500,
                batch_size=10, batch_concurrency=3, bulk_progress_edit_sec=3600)
    return Settings(**{**base, **kw})


def client_for(user_id, tg):
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api.get_tg] = lambda: tg
    c = TestClient(app)
    c.headers["Authorization"] = (
        f"tma {make_init_data(auth_date=int(time.time()), user={'id': user_id, 'first_name': 'Ann'})}")
    return c


@pytest.fixture
def env(monkeypatch):
    """Factory: env(n_videos, **settings) -> (client, tg, scan). Listings have n videos."""
    store.reset()
    batches.reset()
    tg = FakeTg()
    count = {"n": 25}

    def make(n=25, user_id=USER_ID, **kw):
        s = settings(**kw)
        for module in (api, batches, worker):
            monkeypatch.setattr(module, "get_settings", lambda: s)
        count["n"] = n
        c = client_for(user_id, tg)
        data = c.post("/api/tiktok/scan", json={"username": "abc", "limit": "all"}).json()
        return c, tg, data

    monkeypatch.setattr(profiles, "scan", lambda username, limit, attempts=2: profiles.ProfileScan(
        username=username, nickname="", videos=[profiles._video(entry(i), username) for i in range(count["n"])]))
    return make


def send_all(c, data):
    r = c.post(f"/api/tiktok/scan/{data['scan_id']}/send", json={"video_ids": [v["id"] for v in data["videos"]]})
    assert r.status_code == 200, r.text
    return r.json()


def drain():
    out = []
    while (j := store.dequeue(0)) is not None:
        out.append(j)
    return out


def complete(job, status="done", code=None):
    """What the worker does when a bulk video is final."""
    assert batches.item_final(job["bulk_id"], job["bulk_idx"], job["token"], status, code)


def run_to_end(tg, fail=(), toobig=(), max_ticks=500):
    """Drive the dispatcher; returns the order videos were started and the peak in-flight count."""
    started, peak = [], 0
    for _ in range(max_ticks):
        batches.tick(tg)
        wave = drain()
        if not wave and all(j["state"] != "running" for j in batches._jobs.values()):
            break
        peak = max(peak, len(wave))
        for j in wave:
            started.append(j["bulk_idx"])
            if j["bulk_idx"] in fail:
                complete(j, "failed", "E-PRIVATE")
            elif j["bulk_idx"] in toobig:
                complete(j, "toobig", "E-TOOBIG")
            else:
                complete(j)
    return started, peak


# --------------------------------------------------------------------------- select all + batches

def test_select_all_500_videos_makes_one_job_of_50_batches(env):
    c, tg, data = env(500)
    assert data["count"] == 500 and data["max_send"] == 500 and data["batch_size"] == 10
    body = send_all(c, data)
    assert body["total"] == 500 and body["batches"] == 50 and body["batch"] == 1
    assert body["pending"] == 500 and len(body["items"]) == 500
    assert set(body["items"][0]) == {"video_id", "status", "error_code"}   # compact for polling
    assert len(tg.sent) == 1                                                 # one progress message

    started, peak = run_to_end(tg)
    assert started == list(range(500))           # strictly in order, nothing twice
    assert peak <= 3                             # BATCH_CONCURRENCY
    view = c.get(f"/api/tiktok/batches/{body['id']}").json()
    assert view["state"] == "done" and view["done"] == 500 and view["batch"] == 50


def test_batch_two_starts_only_after_batch_one_is_final(env):
    c, tg, data = env(25)
    send_all(c, data)
    started, held = [], None
    for _ in range(6):                           # batch 1 runs 3 at a time; video 9 never finishes
        batches.tick(tg)
        for j in drain():
            started.append(j["bulk_idx"])
            if j["bulk_idx"] == 9:
                held = j
            else:
                complete(j)
    assert started == list(range(10))            # nothing from batch 2 while video 9 is running
    complete(held)
    batches.tick(tg)
    assert [j["bulk_idx"] for j in drain()] == [10, 11, 12]


def test_progress_is_one_edited_message_and_the_end_report_lists_failed_links(env):
    c, tg, data = env(25)
    job_id = send_all(c, data)["id"]
    run_to_end(tg, fail={4}, toobig={17})
    # one progress message, one report; never a message per video
    assert len(tg.sent) == 2
    report = tg.sent[1][1]
    assert data["videos"][4]["url"] in report and data["videos"][17]["url"] in report
    assert "private" in report and "over 50 MB" in report
    texts = [e[2] for e in tg.edits]
    # edits at the batch boundaries (edit interval is 1 h in this test), then the final one
    assert any("Batch 2/3 · 9/25 done · 1 failed" in t for t in texts)
    assert any("Batch 3/3 · 18/25 done · 2 failed" in t for t in texts)
    assert texts[-1] == messages.bulk_finished("abc", 25, 23, 2, cancelled=False)
    assert tg.edits[-1][3] is None               # final edit drops the Cancel button
    assert {e[1] for e in tg.edits} == {901}        # always the same progress message
    assert c.get(f"/api/tiktok/batches/{job_id}").json()["failed"] == 2


def test_progress_edits_are_throttled(env, monkeypatch):
    c, tg, data = env(25, bulk_progress_edit_sec=0)
    send_all(c, data)
    batches.tick(tg)
    first = len(tg.edits)
    batches.tick(tg)                             # nothing changed: no edit
    assert len(tg.edits) == first
    for j in drain():
        complete(j)
    batches.tick(tg)
    assert len(tg.edits) == first + 1



def test_restart_edit_does_not_depend_on_machine_uptime(env, monkeypatch):
    """A fresh CI runner or server: monotonic() is far below BULK_PROGRESS_EDIT_SEC (3600 here)."""
    monkeypatch.setattr(batches.time, "monotonic", lambda: 1.0)
    test_restart_mid_job_resumes_from_the_unfinished_batch(env)

def test_report_is_split_to_fit_telegram():
    failed = [{"url": f"https://www.tiktok.com/@abc/video/{7000000000000000000 + i}", "status": "failed",
               "error_code": "E-FAILED"} for i in range(300)]
    chunks = messages.bulk_report(failed, 50)
    assert len(chunks) > 1 and all(len(ch) <= 4096 for ch in chunks)
    assert sum(ch.count("• ") for ch in chunks) == 300


# --------------------------------------------------------------------------- cancel

def test_cancel_mid_job_stops_the_remaining_batches(env):
    c, tg, data = env(25, daily_download_limit=100)
    job_id = send_all(c, data)["id"]
    batches.tick(tg)
    running = drain()                            # 3 in flight
    view = c.post(f"/api/tiktok/batches/{job_id}/cancel").json()
    assert view["cancelling"] and view["cancelled"] == 22 and view["state"] == "running"
    assert all(store.is_cancelled(j["token"]) for j in running)
    assert store.usage_today(USER_ID) == 3       # 22 never-started videos refunded
    complete(running[0])                         # was already uploading: still sent
    for j in running[1:]:
        complete(j, "cancelled")
    batches.tick(tg)
    assert drain() == []
    final = c.get(f"/api/tiktok/batches/{job_id}").json()
    assert final["state"] == "cancelled" and final["done"] == 1
    assert tg.edits[-1][2] == messages.bulk_finished("abc", 25, 1, 0, cancelled=True)
    c.post(f"/api/tiktok/batches/{job_id}/cancel")   # idempotent: no double refund
    assert store.usage_today(USER_ID) == 3
    assert batches.active_for(USER_ID) is None


def test_cancel_button_and_cancel_command(env, monkeypatch):
    c, tg, data = env(25)
    job_id = send_all(c, data)["id"]
    answered = []
    tg.answer_callback = lambda cid, text=None: answered.append(text)
    cq = {"id": "q1", "from": {"id": USER_ID}, "data": f"bk|x|{job_id}", "message": {}}
    other = {**cq, "from": {"id": OTHER_ID}}
    handlers._handle_callback(other, tg)                 # someone else's job: nothing happens
    assert batches.view(job_id, USER_ID)["cancelling"] is False
    handlers._handle_callback(cq, tg)
    assert answered == [messages.BULK_NOT_RUNNING, messages.BULK_CANCEL_REQUESTED]
    assert batches.view(job_id, USER_ID)["cancelling"] is True

    # /cancel finds the bulk job too
    batches.reset()
    store.reset()
    c, tg, data = env(25)
    job_id = send_all(c, data)["id"]
    monkeypatch.setattr(handlers, "get_settings", lambda: settings())
    handlers._handle_command("/cancel", USER_ID, USER_ID, tg)
    assert tg.sent[-1][1] == messages.BULK_CANCEL_REQUESTED
    assert batches.view(job_id, USER_ID)["cancelling"] is True


# --------------------------------------------------------------------------- one job per user

def test_one_active_bulk_job_per_user(env):
    c, tg, data = env(25)
    first = send_all(c, data)["id"]
    again = c.post("/api/tiktok/scan", json={"username": "abc", "limit": "all"}).json()
    r = c.post(f"/api/tiktok/scan/{again['scan_id']}/send", json={"video_ids": [again["videos"][0]["id"]]})
    assert r.status_code == 409 and r.json()["detail"] == {"code": "E-BUSY", "id": first}
    active = c.get("/api/tiktok/batches/active").json()["batch"]
    assert active["id"] == first and active["items"][0]["title"] == "clip 0"   # full view for reopening


def test_two_users_run_jobs_at_the_same_time(env):
    c1, tg, d1 = env(25)
    j1 = send_all(c1, d1)["id"]
    c2 = client_for(OTHER_ID, tg)
    d2 = c2.post("/api/tiktok/scan", json={"username": "abc", "limit": "all"}).json()
    j2 = send_all(c2, d2)["id"]
    batches.tick(tg)
    wave = drain()
    assert {j["user_id"] for j in wave} == {USER_ID, OTHER_ID}   # interleaved, 3 each
    assert len(wave) == 6
    for j in wave:
        complete(j)
    run_to_end(tg)
    assert c1.get(f"/api/tiktok/batches/{j1}").json()["done"] == 25
    assert c2.get(f"/api/tiktok/batches/{j2}").json()["done"] == 25
    assert batches.view(j1, OTHER_ID) is None and batches.view(j2, USER_ID) is None   # private
    assert c1.get(f"/api/tiktok/batches/{j2}").status_code == 404


def test_single_downloads_are_not_blocked_by_a_running_bulk_job(env, monkeypatch):
    c, tg, data = env(25)
    send_all(c, data)
    batches.tick(tg)                                     # bulk videos are queued
    monkeypatch.setattr(store, "rate_limit_hit", lambda *a: (True, 0))
    r = c.post("/api/downloads", json={"url": "https://www.tiktok.com/@abc/video/7000000000000000099",
                                       "format": "video", "delivery": "device"})
    assert r.status_code == 200, r.text


def test_a_running_single_download_is_still_found_behind_many_bulk_videos(env, monkeypatch):
    c, tg, data = env(25)
    monkeypatch.setattr(store, "rate_limit_hit", lambda *a: (True, 0))
    body = {"url": "https://www.tiktok.com/@abc/video/7000000000000000099", "format": "video",
            "delivery": "device"}
    first = c.post("/api/downloads", json=body).json()["id"]
    for i in range(30):   # 30 bulk videos queued after it (newer rows in the request log)
        store.create_request(USER_ID, f"https://www.tiktok.com/@abc/video/{i}", "tiktok", "video",
                             source="profile")
    r = c.post("/api/downloads", json=body)
    assert r.status_code == 409 and r.json()["detail"] == {"code": "E-BUSY", "id": first}


# --------------------------------------------------------------------------- restart

def test_restart_mid_job_resumes_from_the_unfinished_batch(env):
    backend = jobstore.MemoryJobStore()     # stands in for Postgres: survives the "restart"
    c, tg, data = env(25)
    batches.configure(backend)
    job_id = send_all(c, data)["id"]
    for _ in range(4):                       # finish batch 1
        batches.tick(tg)
        for j in drain():
            complete(j)
    batches.tick(tg)                         # batch 2 starts: 10, 11, 12 running
    for j in drain()[:2]:
        complete(j)                          # 10 and 11 done, 12 lost in the crash

    # ---- restart: process memory and the in-memory queue are gone, the job store is not
    store.reset()
    batches.configure(backend)
    assert batches.active_for(USER_ID) is None
    assert batches.resume() == 1
    view = batches.view(job_id, USER_ID)
    assert view["batch"] == 2 and view["done"] == 12 and view["running"] == 0 and view["pending"] == 13

    batches.tick(tg)
    wave = drain()
    assert [j["bulk_idx"] for j in wave] == [12, 13, 14]   # done videos are not sent again
    assert "restarted" in tg.edits[-1][2] and tg.edits[-1][1] == 901   # same message, edited
    for j in wave:
        complete(j)
    run_to_end(tg)
    assert batches.view(job_id, USER_ID)["done"] == 25


def test_restart_keeps_a_cancel_and_finishes_the_job(env):
    backend = jobstore.MemoryJobStore()
    c, tg, data = env(25)
    batches.configure(backend)
    job_id = send_all(c, data)["id"]
    batches.tick(tg)
    c.post(f"/api/tiktok/batches/{job_id}/cancel")
    store.reset()
    batches.configure(backend)
    batches.resume()
    batches.tick(tg)
    assert drain() == []
    assert batches.view(job_id, USER_ID)["state"] == "cancelled"


def test_a_database_outage_does_not_stop_the_job(env, monkeypatch):
    c, tg, data = env(25)
    backend = jobstore.MemoryJobStore()
    batches.configure(backend)

    def down(*a, **k):
        raise ConnectionError("db down")

    for name in ("insert", "save_job", "save_item", "move_status"):
        monkeypatch.setattr(backend, name, down)
    send_all(c, data)
    started, _ = run_to_end(tg)
    assert started == list(range(25))


def test_dispatcher_errors_do_not_stop_other_jobs(env, monkeypatch):
    c, tg, data = env(25)
    send_all(c, data)
    c2 = client_for(OTHER_ID, tg)
    d2 = c2.post("/api/tiktok/scan", json={"username": "abc", "limit": "all"}).json()
    j2 = send_all(c2, d2)["id"]
    real = batches._step
    monkeypatch.setattr(batches, "_step", lambda tg_, jid: real(tg_, jid) if jid == j2 else 1 / 0)
    assert batches.tick(tg) == 3


# --------------------------------------------------------------------------- worker side

@pytest.fixture
def bulk_job(env, monkeypatch, tmp_path):
    """One running bulk job with one video handed to the worker. Returns (job, tg, calls)."""
    c, tg, data = env(1, temp_dir=str(tmp_path), max_job_attempts=3)
    send_all(c, data)
    batches.tick(tg)
    (job,) = drain()
    monkeypatch.setattr(worker.time, "sleep", lambda s: None)
    tg.files = []

    def send_file(chat_id, fmt, path, caption):
        tg.files.append(path)
        return "FID"

    tg.send_file = send_file
    return job, tg


def fake_download(outcomes, seen):
    """outcomes: list of DownloadError codes or "ok", consumed per call; records the quality."""
    def download(url, fmt, workdir, max_bytes, *, quality=None, **kw):
        seen.append((quality, workdir))
        outcome = outcomes.pop(0)
        if outcome != "ok":
            raise DownloadError(outcome)
        path = os.path.join(workdir, "media.mp4")
        with open(path, "wb") as fh:
            fh.write(b"x" * 10)
        return DownloadResult(path=path, title="clip", duration=5, size=10)
    return download


def run_worker(tg):
    while (j := store.dequeue(0)) is not None:
        worker.process(j, tg)


def item(job):
    return batches.view(job["bulk_id"], USER_ID)["items"][job["bulk_idx"]]


def test_failed_video_is_retried_twice_then_skipped(bulk_job, monkeypatch):
    job, tg = bulk_job
    seen = []
    monkeypatch.setattr(worker, "download", fake_download(["E-FAILED"] * 3, seen))
    worker.process(job, tg)
    run_worker(tg)
    assert len(seen) == 3                                   # 1 try + 2 retries
    assert item(job)["status"] == "failed" and item(job)["error_code"] == "E-FAILED"
    assert [s for s in tg.sent[1:]] == []                   # no per-video message


def test_failed_video_mid_batch_recovers_on_retry(bulk_job, monkeypatch):
    job, tg = bulk_job
    seen = []
    monkeypatch.setattr(worker, "download", fake_download(["E-FAILED", "ok"], seen))
    worker.process(job, tg)
    run_worker(tg)
    assert item(job)["status"] == "done" and len(seen) == 2


def test_file_over_50_mb_falls_back_to_lower_quality(bulk_job, monkeypatch):
    job, tg = bulk_job
    seen = []
    monkeypatch.setattr(worker, "download", fake_download(["E-TOOBIG", "ok"], seen))
    worker.process(job, tg)
    run_worker(tg)
    assert [q for q, _ in seen] == [None, 480]
    assert item(job)["status"] == "done" and len(tg.files) == 1


def test_file_too_big_even_at_360p_is_reported_as_a_link(bulk_job, monkeypatch):
    job, tg = bulk_job
    seen = []
    monkeypatch.setattr(worker, "download", fake_download(["E-TOOBIG"] * 3, seen))
    worker.process(job, tg)
    run_worker(tg)
    assert [q for q, _ in seen] == [None, 480, 360]
    assert item(job)["status"] == "toobig"
    batches.tick(tg)                                         # job over: report with the link
    assert job["url"] in tg.sent[-1][1]


def test_telegram_413_also_triggers_the_fallback(bulk_job, monkeypatch):
    job, tg = bulk_job
    seen = []
    monkeypatch.setattr(worker, "download", fake_download(["ok", "ok"], seen))
    calls = []

    def send_file(chat_id, fmt, path, caption):
        calls.append(path)
        if len(calls) == 1:
            raise TelegramError("Request Entity Too Large", code=413)
        return "FID"

    tg.send_file = send_file
    worker.process(job, tg)
    run_worker(tg)
    assert [q for q, _ in seen] == [None, 480] and item(job)["status"] == "done"


def test_flood_control_left_over_is_retried(bulk_job, monkeypatch):
    job, tg = bulk_job
    seen = []
    monkeypatch.setattr(worker, "download", fake_download(["ok", "ok"], seen))
    calls = []

    def send_file(chat_id, fmt, path, caption):
        calls.append(path)
        if len(calls) == 1:
            raise TelegramError("Too Many Requests: retry after 120", code=429, retry_after=120)
        return "FID"

    tg.send_file = send_file
    worker.process(job, tg)
    run_worker(tg)
    assert len(calls) == 2 and item(job)["status"] == "done"
    assert [q for q, _ in seen] == [None, None]   # a plain retry, not the "too big" quality fallback


@pytest.mark.parametrize("exc,too_big", [
    (TelegramError("Request Entity Too Large", code=413), True),
    (TelegramError("HTTP 413"), True),                                    # no JSON body, no code
    (TelegramError("Too Many Requests: retry after 9", code=429, retry_after=9), False),
    (TelegramError("Bad Request: too many buttons", code=400), False),
])
def test_only_a_real_413_counts_as_too_big(exc, too_big):
    assert worker._too_big(exc) is too_big


def test_each_file_is_deleted_right_after_it_is_sent(bulk_job, monkeypatch):
    job, tg = bulk_job
    seen = []
    monkeypatch.setattr(worker, "download", fake_download(["ok"], seen))
    worker.process(job, tg)
    assert tg.files and not os.path.exists(seen[0][1])      # job folder removed in finally


def test_cancelled_running_video_stops_before_upload(bulk_job, monkeypatch):
    job, tg = bulk_job
    monkeypatch.setattr(worker, "download", fake_download(["ok"], []))
    batches.cancel(job["bulk_id"], USER_ID)
    worker.process(job, tg)
    assert tg.files == [] and item(job)["status"] == "cancelled"


def test_lower_quality_ladder():
    assert [worker.lower_quality(q) for q in (None, 1080, 720, 480, 360)] == [480, 720, 480, 360, None]
