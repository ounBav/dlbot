"""Job store contract (app/jobstore.py), run against both backends.

The Postgres case needs a real database and is skipped unless TEST_DATABASE_URL is set, e.g.:
  docker run --rm -d -p 55432:5432 -e POSTGRES_PASSWORD=pw postgres:16
  TEST_DATABASE_URL=postgresql://postgres:pw@localhost:55432/postgres pytest tests/test_jobstore.py
Never point it at production: the test deletes its own rows only, but it creates the tables.
"""

import os
import time
import uuid

import pytest

from app import jobstore

PG_URL = os.environ.get("TEST_DATABASE_URL", "")


@pytest.fixture(params=["memory", "postgres"])
def backend(request):
    if request.param == "memory":
        return jobstore.MemoryJobStore()
    if not PG_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    b = jobstore.PostgresJobStore(PG_URL)
    b.init()
    b.init()   # idempotent (runs on every startup)
    return b


def make_job(n=3):
    return {
        "id": f"t-{uuid.uuid4().hex[:12]}", "user_id": 42, "username": "abc", "state": "running",
        "cancelled": False, "batch_size": 10, "concurrency": 2, "batch_start": 0,
        "status_message_id": 901, "created_at": time.time(), "finished_at": None,
        "items": [{"idx": i, "video_id": str(7000 + i), "url": f"https://www.tiktok.com/@abc/video/{7000 + i}",
                   "title": f"clip {i}", "thumbnail": None, "duration": 5, "status": "pending",
                   "error_code": None} for i in range(n)],
    }


def test_round_trip_updates_and_resume_query(backend):
    job = make_job()
    backend.insert(job)
    backend.save_item(job["id"], 0, status="done")
    backend.save_item(job["id"], 1, status="running")
    backend.save_item(job["id"], 2, status="failed", error_code="E-PRIVATE")
    backend.save_job(job["id"], batch_start=10, evil="ignored")   # unknown fields are dropped
    backend.move_status(job["id"], "running", "pending")

    loaded = backend.load(job["id"])
    assert loaded["batch_start"] == 10 and loaded["status_message_id"] == 901
    assert [it["status"] for it in loaded["items"]] == ["done", "pending", "failed"]
    assert loaded["items"][2]["error_code"] == "E-PRIVATE" and loaded["items"][0]["title"] == "clip 0"
    assert job["id"] in [j["id"] for j in backend.load_running()]

    backend.save_job(job["id"], state="done", finished_at=time.time() - 10 * 86400)
    assert job["id"] not in [j["id"] for j in backend.load_running()]
    assert backend.prune() >= 1
    assert backend.load(job["id"]) is None


def test_from_url_falls_back_to_memory(monkeypatch):
    import psycopg

    assert isinstance(jobstore.from_url(""), jobstore.MemoryJobStore)
    calls = []

    def unreachable(self):
        calls.append(1)
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(jobstore.PostgresJobStore, "_connect", unreachable)
    bad = jobstore.from_url("postgresql://nobody:x@db.invalid/none")
    assert isinstance(bad, jobstore.MemoryJobStore) and len(calls) == 2   # one reconnect attempt


def test_restart_resume_through_postgres(monkeypatch):
    """batches + a fresh PostgresJobStore (new connection, empty memory) = a Render restart."""
    if not PG_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    from app import batches, store
    from app.config import Settings

    from .test_batches import FakeTg, complete, drain

    s = Settings(_env_file=None, bot_token="1:x", batch_size=10, batch_concurrency=3, bulk_progress_edit_sec=3600)
    monkeypatch.setattr(batches, "get_settings", lambda: s)
    store.reset()
    batches.configure(jobstore.PostgresJobStore(PG_URL))
    tg = FakeTg()
    videos = [{"id": str(8000 + i), "url": f"https://www.tiktok.com/@abc/video/{8000 + i}", "title": f"c{i}"}
              for i in range(25)]
    job_id = batches.new_id()
    batches.create(job_id, 42, "abc", videos, status_message_id=901)
    for _ in range(4):
        batches.tick(tg)
        for j in drain():
            complete(j)
    batches.tick(tg)
    drain()                                         # batch 2 in flight when the process dies

    store.reset()
    batches.configure(jobstore.PostgresJobStore(PG_URL))
    assert batches.resume() >= 1
    view = batches.view(job_id, 42)
    assert view["batch"] == 2 and view["done"] == 10 and view["running"] == 0
    batches.tick(tg)
    assert [j["bulk_idx"] for j in drain()] == [10, 11, 12]
    batches.cancel(job_id, 42)                      # leave nothing running in the shared test DB
