"""Durable state for TikTok profile bulk jobs (app/batches.py), so a restart resumes them.

Only bulk-job state lives here: job id, owner, video list (id, url, title), the index of the first
video of the current batch, per-video status and the progress message id. Everything else stays in
the in-memory store (app/store.py). No media is ever stored.

Two backends with the same methods:
  - PostgresJobStore: DATABASE_URL set (Neon free tier in production). Survives Render restarts.
  - MemoryJobStore:   DATABASE_URL empty (tests, local dev). A restart forgets running jobs.

Writes are write-through from app/batches.py and best effort: a database hiccup is logged and the
job keeps running from memory; only resume-after-restart is degraded until the next write.
Finished jobs are deleted after KEEP_FINISHED_SEC.
"""

import copy
import logging
import threading
import time

log = logging.getLogger("jobstore")

KEEP_FINISHED_SEC = 86400
JOB_FIELDS = ("state", "batch_start", "cancelled", "status_message_id", "finished_at")
ITEM_FIELDS = ("status", "error_code")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bulk_jobs (
    id                TEXT PRIMARY KEY,
    user_id           BIGINT NOT NULL,
    username          TEXT NOT NULL,
    state             TEXT NOT NULL,              -- running | done | cancelled
    cancelled         BOOLEAN NOT NULL DEFAULT FALSE,
    batch_size        INTEGER NOT NULL,
    concurrency       INTEGER NOT NULL,
    batch_start       INTEGER NOT NULL DEFAULT 0, -- index of the first video of the current batch
    status_message_id BIGINT,
    created_at        DOUBLE PRECISION NOT NULL,  -- epoch seconds
    finished_at       DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS bulk_jobs_state ON bulk_jobs (state);
CREATE TABLE IF NOT EXISTS bulk_items (
    job_id     TEXT NOT NULL REFERENCES bulk_jobs (id) ON DELETE CASCADE,
    idx        INTEGER NOT NULL,
    video_id   TEXT NOT NULL,
    url        TEXT NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    thumbnail  TEXT,
    duration   INTEGER,
    status     TEXT NOT NULL DEFAULT 'pending',   -- pending | running | done | failed | toobig | cancelled
    error_code TEXT,
    PRIMARY KEY (job_id, idx)
);
"""

_JOB_COLS = ("id", "user_id", "username", "state", "cancelled", "batch_size", "concurrency",
             "batch_start", "status_message_id", "created_at", "finished_at")
_ITEM_COLS = ("idx", "video_id", "url", "title", "thumbnail", "duration", "status", "error_code")


class MemoryJobStore:
    """Same interface as PostgresJobStore, kept in this process only."""

    durable = False

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs: dict[str, dict] = {}

    def init(self) -> None:
        pass

    def insert(self, job: dict) -> None:
        with self._lock:
            self._jobs[job["id"]] = copy.deepcopy(job)

    def save_job(self, job_id: str, **fields) -> None:
        with self._lock:
            if job_id in self._jobs:
                self._jobs[job_id].update({k: fields[k] for k in fields if k in JOB_FIELDS})

    def save_item(self, job_id: str, idx: int, **fields) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job["items"][idx].update({k: fields[k] for k in fields if k in ITEM_FIELDS})

    def move_status(self, job_id: str, old: str, new: str) -> None:
        with self._lock:
            for it in (self._jobs.get(job_id) or {}).get("items", []):
                if it["status"] == old:
                    it["status"] = new

    def load_running(self) -> list[dict]:
        with self._lock:
            return [copy.deepcopy(j) for j in self._jobs.values() if j["state"] == "running"]

    def load(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return copy.deepcopy(job) if job else None

    def prune(self, older_than: float = KEEP_FINISHED_SEC) -> int:
        cutoff = time.time() - older_than
        with self._lock:
            gone = [k for k, j in self._jobs.items() if j.get("finished_at") and j["finished_at"] < cutoff]
            for k in gone:
                del self._jobs[k]
            return len(gone)


class PostgresJobStore:
    """psycopg 3, one autocommit connection shared under a lock, reconnected when it drops
    (Neon closes idle connections when its compute scales to zero)."""

    durable = True

    def __init__(self, dsn: str, connect_timeout: int = 10):
        self._dsn = dsn
        self._timeout = connect_timeout
        self._lock = threading.Lock()
        self._conn = None

    def _connect(self):
        import psycopg   # imported lazily: tests and local dev without DATABASE_URL do not need it

        # prepare_threshold=None: Neon's pooled endpoint (PgBouncer, transaction mode) does not
        # support server-side prepared statements.
        return psycopg.connect(self._dsn, autocommit=True, connect_timeout=self._timeout,
                               prepare_threshold=None)

    def _run(self, fn):
        """fn(conn) with one reconnect on a dropped connection."""
        import psycopg

        with self._lock:
            for attempt in (1, 2):
                try:
                    if self._conn is None or self._conn.closed:
                        self._conn = self._connect()
                    return fn(self._conn)
                except (psycopg.OperationalError, psycopg.InterfaceError):
                    try:
                        if self._conn is not None:
                            self._conn.close()
                    finally:
                        self._conn = None
                    if attempt == 2:
                        raise

    def init(self) -> None:
        self._run(lambda c: c.execute(SCHEMA))

    def insert(self, job: dict) -> None:
        def fn(conn):
            with conn.transaction():
                conn.execute(
                    f"INSERT INTO bulk_jobs ({', '.join(_JOB_COLS)}) "
                    f"VALUES ({', '.join(['%s'] * len(_JOB_COLS))})",
                    [job.get(c) for c in _JOB_COLS])
                with conn.cursor() as cur:
                    cur.executemany(
                        f"INSERT INTO bulk_items (job_id, {', '.join(_ITEM_COLS)}) "
                        f"VALUES (%s, {', '.join(['%s'] * len(_ITEM_COLS))})",
                        [[job["id"], *[it.get(c) for c in _ITEM_COLS]] for it in job["items"]])
        self._run(fn)

    def save_job(self, job_id: str, **fields) -> None:
        cols = [k for k in fields if k in JOB_FIELDS]   # whitelist: column names are never user input
        if cols:
            self._run(lambda c: c.execute(
                f"UPDATE bulk_jobs SET {', '.join(f'{k} = %s' for k in cols)} WHERE id = %s",
                [fields[k] for k in cols] + [job_id]))

    def save_item(self, job_id: str, idx: int, **fields) -> None:
        cols = [k for k in fields if k in ITEM_FIELDS]
        if cols:
            self._run(lambda c: c.execute(
                f"UPDATE bulk_items SET {', '.join(f'{k} = %s' for k in cols)} WHERE job_id = %s AND idx = %s",
                [fields[k] for k in cols] + [job_id, idx]))

    def move_status(self, job_id: str, old: str, new: str) -> None:
        """Every video of the job in status `old` gets `new` (cancel, resume)."""
        self._run(lambda c: c.execute(
            "UPDATE bulk_items SET status = %s WHERE job_id = %s AND status = %s", [new, job_id, old]))

    def _load_where(self, where: str, params: list) -> list[dict]:
        def fn(conn):
            rows = conn.execute(f"SELECT {', '.join(_JOB_COLS)} FROM bulk_jobs WHERE {where}", params).fetchall()
            jobs = []
            for row in rows:
                job = dict(zip(_JOB_COLS, row))
                items = conn.execute(
                    f"SELECT {', '.join(_ITEM_COLS)} FROM bulk_items WHERE job_id = %s ORDER BY idx",
                    [job["id"]]).fetchall()
                job["items"] = [dict(zip(_ITEM_COLS, it)) for it in items]
                jobs.append(job)
            return jobs
        return self._run(fn)

    def load_running(self) -> list[dict]:
        return self._load_where("state = 'running'", [])

    def load(self, job_id: str) -> dict | None:
        found = self._load_where("id = %s", [job_id])
        return found[0] if found else None

    def prune(self, older_than: float = KEEP_FINISHED_SEC) -> int:
        cutoff = time.time() - older_than
        return self._run(lambda c: c.execute(
            "DELETE FROM bulk_jobs WHERE finished_at IS NOT NULL AND finished_at < %s", [cutoff]).rowcount)


def from_url(database_url: str):
    """Pick the backend. Falls back to memory (and says so) if Postgres is unreachable at startup,
    so the bot keeps answering; bulk jobs then do not survive a restart."""
    if not database_url:
        log.warning("DATABASE_URL is not set: bulk jobs will not survive a restart")
        return MemoryJobStore()
    backend = PostgresJobStore(database_url)
    try:
        backend.init()
        backend.prune()
    except Exception:
        log.exception("bulk job database unavailable; using memory (no resume after restart)",
                      extra={"code": "E-DB"})
        return MemoryJobStore()
    log.info("bulk job store: postgres")
    return backend
