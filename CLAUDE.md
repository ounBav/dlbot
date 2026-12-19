# CLAUDE.md — Media Downloader Bot (v1 / MVP)

Telegram bot: user sends a public TikTok, Douyin, YouTube or Facebook link → bot offers 🎬 Video / 🎵 Audio → bot downloads with yt-dlp and sends the file back. No media is stored after delivery.
Mini App: same pipeline, plus preview, quality pick and "Save to device": the finished file is served from `/api/files/<token>` (random 32-byte token) for `FILE_TTL_MIN` (15 min), then deleted (owner decision, 2026-11-22).
Mini App "TikTok profile" tab: enter `@username`, list the last 10/50/100/all (cap `PROFILE_MAX_VIDEOS`, default 500) public videos with yt-dlp flat extraction (no download), pick videos (or **Select all**: every listed video, up to `PROFILE_MAX_SEND`, default 500), and the bot sends them to the chat. The selection becomes one **bulk job** (`app/batches.py`) split into batches of `BATCH_SIZE` (default 10), processed in order: batch N+1 starts only when every video of batch N is final; inside a batch at most `BATCH_CONCURRENCY` (default 2) videos are queued at once. One edited progress message in the chat ("Batch 7/50 · 63/500 done · 2 failed", with a 🛑 Cancel button) and one final report of the links not sent. Failed videos retry up to `MAX_JOB_ATTEMPTS`; files over `MAX_UPLOAD_MB` fall back 720→480→360p, then are listed as links. One running job per user (`E-BUSY` with its id); cancel drops pending videos and refunds their quota. Bulk-job state (job id, video list, current batch index, per-video status) is written to Postgres (Neon free tier, `DATABASE_URL`, `app/jobstore.py`) so a restart resumes the job from its unfinished batch (owner decision, 2026-11-24: the only durable state; everything else stays in memory). The listing itself is one-time, in memory only: dropped on send, new search, Back, app close (`pagehide` → discard), after `PROFILE_SCAN_TTL_MIN`, or on restart (owner decision, 2026-11-22; this is the one approved exception to "no playlists/channels").

This file is the source of truth for Claude Code. Read it fully before changing code.

## 1. Working agreements

- **Plan, then build.** For each task below: state the plan in 3–5 lines, make the change, run the verification, then report.
- **Small steps.** One task = one commit (Conventional Commits: `feat:`, `fix:`, `test:`, `chore:`). Do not batch unrelated changes.
- **Ask before** changing the stack, adding a dependency, changing the hosting model, or touching anything in "Boundaries".
- **Verify before claiming done.** Run `pytest` and `python -m compileall app` and show the output. Do not say something works unless you ran it.
- **No invented APIs.** If you are unsure about a yt-dlp option or a Telegram Bot API field, check the official docs or the installed package source (`python -c "import yt_dlp, inspect; ..."`) rather than guessing.

## 2. Stack (fixed)

| Layer | Choice | Notes |
|---|---|---|
| Language | Python 3.12 | |
| Updates | Telegram long polling (`app/poller.py`, `getUpdates`) | Thread in the web process. No webhook, no public URL, no tunnel (owner decision, 2026-11-22). One poller per bot token. |
| HTTP | FastAPI + uvicorn | Render **web service**, single instance, single process (`--workers 1`). Serves `/health` and the Mini App `/api` only. |
| Worker | Threads inside the web process (`app/worker.py` `WorkerPool`) | Started/stopped by the FastAPI lifespan. `WORKER_CONCURRENCY` threads. |
| Queue / cache / rate limit / users / request log | In-memory singleton (`app/store.py` `MemoryStore`) | No Redis (owner decision, 2026-11-22). Everything resets on restart/redeploy. Never scale the service beyond 1 instance/process. |
| Bulk-job state only | Neon Postgres (`DATABASE_URL`, `app/jobstore.py`, psycopg 3) | Owner decision, 2026-11-24. Tables `bulk_jobs`, `bulk_items`, created on startup; finished jobs deleted after 24 h. Empty `DATABASE_URL` = memory fallback (tests, local dev). |
| Download | yt-dlp + ffmpeg | Called as a Python library. Never via `shell=True` or a shell string. |
| Telegram | Bot API over HTTPS (`httpx`) | `getUpdates` long polling (`POLL_TIMEOUT`, default 25 s). Private chats only in v1. |
| Hosting | Render (Blueprint in `render.yaml`) | Docker runtime, one bot service + the Mini App static site. |
| Removed | MQTT | Out of scope. Do not reintroduce without an approved requirement. |

Note: the original brief said "Vercel". Vercel is not used because downloads and ffmpeg need a persistent process. The bot runs on Render.

## 3. Architecture

```
Telegram ◀──getUpdates── Poller thread (app/poller.py, inside the web process)
                        │ deleteWebhook on start, offset/dedupe update_id, rate limit, route
                        ├──▶ store (in-memory singleton: req, claim, cancel, fid, users, request log)
                        └──▶ store.enqueue(job)  (queue.Queue)
queue ──get──▶ WorkerPool threads (app/worker.py, same process)
                        ├── yt-dlp download to TEMP_DIR/job-*/ (default ./tmp)
                        ├── Telegram sendVideo / sendAudio (file_id returned)
                        ├──▶ store fid cache + request log
                        └── rmtree job dir in `finally`; leftovers wiped on startup
```

### Module map

| File | Responsibility |
|---|---|
| `app/main.py` | Process entry: lifespan starts/stops `Poller` + `WorkerPool`; FastAPI `/health` and Mini App `/api` |
| `app/poller.py` | `getUpdates` loop: offset, dedupe, backoff (network, 409 conflict, 429 retry_after, 401), calls `handle_update` |
| `app/handlers.py` | Routes messages, commands, inline callbacks. Builds jobs. No downloading. |
| `app/worker.py` | `WorkerPool` threads: job loop, retries, cancel checks, status edits, temp cleanup |
| `app/downloader.py` | yt-dlp wrapper, `DownloadError` codes, `classify_error` |
| `app/tg.py` | Telegram HTTP client; `TelegramError` on any `ok: false`; per-chat send throttle (`TG_SEND_INTERVAL_SEC`) and 429 `retry_after` waits (≤ `TG_MAX_RETRY_AFTER`) |
| `app/store.py` | All state: in-memory `MemoryStore` singleton (queue, pending requests, cache, rate limit, cancel, users/bans, request log, stats) |
| `app/messages.py` | **All user-facing text.** Never hard-code user strings elsewhere. |
| `app/url_utils.py` | URL extraction, host allow-list, `url_hash` |
| `app/douyin.py` | Douyin links (cookies: `DOUYIN_COOKIES_FILE`, applied in `downloader._source`): video id parsing (`/video/<id>`, `/share/video/<id>`, `?modal_id=`), `v.douyin.com` short-link resolution (manual redirects, Douyin hosts + https only, no cookies), canonical `www.douyin.com/video/<id>`. Called by `downloader._source` on the worker/probe threads, never on the poller. yt-dlp runs with `allowed_extractors=["douyin"]` for these. |
| `app/config.py` | `Settings` (pydantic-settings), read from env / `.env` |
| `app/log.py` | JSON logging. Pass `extra={"req_id", "user_id", "platform", "code"}`. |
| `app/api.py` | Mini App HTTP API under `/api` (me, info preview, create/list/get/cancel downloads, `files/<token>`). Read-only on polls. |
| `app/profiles.py` | TikTok profile listing (flat yt-dlp, `tiktok:user`): username parsing, URL built server-side (SSRF), error codes. Needs `curl-cffi`. |
| `app/batches.py` | TikTok profile bulk jobs: batches of `BATCH_SIZE` in order, `BATCH_CONCURRENCY` per batch; `tick()` run by the dispatcher thread; `item_final()` called by the worker; progress message edits + final report; cancel; `resume()` on startup; view for `/api/tiktok/batches/*` |
| `app/jobstore.py` | Durable bulk-job state: `PostgresJobStore` (Neon) or `MemoryJobStore`; write-through, best effort |
| `app/jobs.py` | `submit()`: cache hit or enqueue. Shared by chat callbacks and the Mini App API. |
| `app/webapp_auth.py` | Validates Mini App `initData` (HMAC with the bot token, `auth_date` max age) |

Paths above are relative to `apps/bot/`. The repo is a monorepo:

| Path | What |
|---|---|
| `apps/bot/` | Python bot: long polling + in-process workers (one Docker image, one process) |

The Telegram Mini App itself lives in the separate `mini_app` repo (Vue 3 + Vite + Tailwind), which
consumes this API, including the bulk-job endpoints under `/api/tiktok/batches/*`. It has its own
README, tests and Render/Vercel deploy config.

Mini App job stages (store progress `job:<db_id>`, then the request log): `queued → downloading → (retrying) → (processing) → uploading → done | failed | cancelled` (device delivery skips `uploading`; `done` then carries the file link while it is valid). The API reports `expired` when a job is not final, its progress hash is gone, and it is older than `REQUEST_TTL`.

### Callback protocol

`callback_data` is `dl|<v|a>|<token>` (≤64 bytes), or `bk|x|<bulk job id>` for the Cancel button of a bulk progress message. The **token** keys a store entry `req:<token>` holding `{url, platform, user_id}` for 1 hour. Never put a URL directly in callback data.

### Job payload (in-memory `queue.Queue` in `store`)

```json
{"token": "...", "db_id": "uuid", "fmt": "video|audio", "url": "...", "platform": "youtube|tiktok|facebook|douyin",
 "user_id": 123, "chat_id": 123, "message_id": 456, "attempt": 1}
```

### Error codes (user-facing, from `messages.ERROR_TEXT`)

| Code | Meaning | Retried? |
|---|---|---|
| `E-UNSUPPORTED` | Host not allowed or extractor cannot read link | no |
| `E-PRIVATE` | Private, members-only, age-gated, login required | no |
| `E-TOOBIG` | Over `MAX_UPLOAD_MB` (download or Telegram 413) | no |
| `E-BLOCKED` | The platform refuses this server (Douyin: "fresh cookies are needed") | no |
| `E-FAILED` | Anything else (network, extractor break, unexpected) | yes, up to `MAX_JOB_ATTEMPTS` |

Mini App profile tab only (`/api/tiktok/*`): `E-USERNAME` (bad handle), `E-PROFILE` (unknown profile or TikTok refused; retried `PROFILE_SCAN_ATTEMPTS` times), `E-NOVIDEOS`, `E-SCANGONE` (listing expired/used), `E-TOOMANY` (`max`), `E-QUOTA` (`remaining`: batch larger than today's quota left). A batch counts against the daily limit only (all or nothing, `store.reserve_daily`); the per-minute window does not apply.

## 4. Functional scope (v1)

Reference IDs from the system analysis. Implement and test each.

| ID | Requirement | Current status in scaffold |
|---|---|---|
| FR-01 | Detect TikTok/YouTube/Facebook/Douyin links, incl. short links | Done (`url_utils`, `douyin`). Test short links for real. |
| FR-02 | Inline keyboard 🎬 Video / 🎵 Audio | Done |
| FR-03 | Download, send with caption | Done (verify end-to-end) |
| FR-04 | TikTok no-watermark when the extractor exposes it; otherwise say so | **TODO** (see Phase 3) |
| FR-05 | Reject invalid/unsupported links clearly | Done |
| FR-06 | Progress states queued → downloading → uploading | Done (message edits) |
| FR-07 | Rate limit 5/min; daily cap `DAILY_DOWNLOAD_LIMIT` (0 = unlimited, the default since 2026-11-24) | Done (`store.rate_limit_hit`, tested) |
| FR-08 | Refuse files over limit, suggest audio | Done |
| FR-09 | Instant resend via cached `file_id` | Done (in memory; lost on restart) |
| FR-10 | Log each request | Done (in-memory request log, last 5000, lost on restart) + JSON logs |
| FR-11 | Admin ban/unban | Done (`/admin ban|unban`; bans are in memory and reset on restart) |
| FR-12 | Second language via `/language` | **Not started** (Could priority) |

Commands: `/start /help /status /cancel /terms /admin`. Plus `/language` when FR-12 is built.

## 5. Non-functional requirements (must hold)

- **NFR-01** update handling stays small (route + enqueue): updates are processed in order on the poller thread, so a slow handler delays everyone.
- **NFR-03** failed jobs retry with backoff; updates are idempotent (`dedupe_update`).
- **NFR-05** verify `X-Telegram-Bot-Api-Secret-Token` with `hmac.compare_digest`. Never log the bot token.
- **NFR-06** only allow-listed hosts reach yt-dlp. No shell. SSRF: never fetch a URL that isn't on the allow-list.
- **NFR-07** temp media is deleted in `finally`; leftover `job-*` folders are removed on startup. Mini App "save to device" folders are kept until their link expires (`FILE_TTL_MIN`), then the janitor thread deletes them. The request log is in memory only (bounded).
- **NFR-08** JSON logs; alert when error rate >20% over 15 min (configure in Render, Phase 6).
- **NFR-09** yt-dlp pinned to an exact version. Weekly smoke-test job (Phase 5).

## 6. Boundaries (do NOT do without asking)

- Do not store downloaded media beyond the job. Only exception: Mini App "save to device" files, kept on the instance's temp disk for `FILE_TTL_MIN` (owner decision, 2026-11-22). No S3, no persistent volumes for media.
- Do not add DRM, login, cookie, or proxy bypass code. If YouTube blocks datacenter IPs, the decision goes back to the owner (see Open Questions). One approved exception (owner decision, 2026-12-19): `DOUYIN_COOKIES_FILE`, an operator-supplied, not-logged-in Douyin session cookie file, passed to yt-dlp for Douyin URLs only, as a private per-call temp copy (`ck-*` in `TEMP_DIR`, deleted after the call and on startup). Never log its contents, never serve it, never use it for other platforms.
- Do not add group chat support, payments, a web UI, or playlists/channels. Exception: the Mini App TikTok profile tab (owner decision, 2026-11-22, see top).
- Do not add MQTT.
- Do not commit `.env` or any secret. Secrets belong in Render env vars.
- Do not change the message wording in `messages.py` without asking. Product owns the copy.

## 7. Commands

```bash
# setup
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

# quality gate (run before every commit; from apps/bot)
python -m compileall -q app scripts tests
pytest -q

# local stack: bot (polling + workers, :8000 /health). Use a dev bot token.
cp apps/bot/.env.example apps/bot/.env && docker compose up --build

# Mini App: separate mini_app repo (npm run check && npm test there)

# run without docker (needs ffmpeg). One process runs polling + workers.
uvicorn app.main:app --port 8000

```

## 8. Build plan for Claude Code (do in order)

Each phase ends with a verification gate. Do not start the next phase until the gate passes.

### Phase 1 — Verify the scaffold
- [ ] Create a venv, install `requirements-dev.txt`.
- [ ] `pytest -q` passes (URL, downloader classification, messages).
- [ ] `docker compose up --build` starts the bot (polling + workers). `curl localhost:8000/health` returns `{"status":"ok"}`.
- **Gate:** all three succeed. Report any failure with the exact error before changing code.

### Phase 2 — Unit tests for core logic
- [ ] `tests/test_store.py`: rate limit (per minute and per day, against the in-memory store), `claim` is one-shot, `dedupe_update`, `cancel` flag.
- [ ] `tests/test_handlers.py`: mock `TelegramClient` and `db`/`store` with `monkeypatch`. Cover: plain link → keyboard; unsupported host → UNSUPPORTED; `/start`, `/help`, unknown command; non-admin `/admin` gets UNKNOWN_COMMAND; banned user gets BANNED; callback from another user is ignored; duplicate tap enqueues once; cached file_id is sent without enqueueing.
- [x] `tests/test_poller.py` / `tests/test_app.py`: offset advances, duplicate `update_id` processed once, backoff on errors, end-to-end link → file with temp cleanup.
- **Gate:** `pytest -q` green. Coverage of `handlers.py` and `main.py` ≥ 80% (`pytest --cov` with `pytest-cov` added to dev deps).

### Phase 3 — yt-dlp spike and FR-04
- [ ] Write `scripts/spike_download.py`: takes a list of URLs (10 per platform, public videos), runs `downloader.download` for `video` and `audio`, prints title, size, duration, elapsed time, and the error code. Output a Markdown table.
- [ ] Run it **from a Render worker** (one-off job or temporary worker). Record results in `docs/spike-results.md`.
- [ ] Pin `yt-dlp` to the exact version used in the spike (`requirements.txt`).
- [ ] For TikTok: inspect `info["formats"]` for watermark-free streams. Implement a format filter in `downloader._options` if one exists. If none exists, the bot must say so (FR-04): add `messages.TIKTOK_WATERMARK_NOTE` and show it in the caption.
- **Gate:** the spike table exists. Each platform has a pass or fail verdict with evidence. If YouTube fails from Render IPs, **stop and report** (decision needed: cookies, proxy, or drop YouTube from v1).

### Phase 4 — Protection and UX polish
- [ ] Add FR-06 "retrying" path test (`E-FAILED` re-enqueues with `attempt+1`, stops at `MAX_JOB_ATTEMPTS`).
- [ ] Implement `/cancel` end-to-end test: cancel during download stops before upload and sets `cancelled`.
- [ ] Implement FR-12: `/language` with an inline keyboard (en, km). Add Khmer strings to `messages.py` behind a `t(key, lang)` helper. Store language in `users.language`. Ask for the Khmer copy from the owner before writing it.
- **Gate:** tests green; manual test in Telegram of happy path (video + audio), rate limit, `/cancel`, unsupported link.

### Phase 5 — Operations
- [ ] Add `scripts/cleanup_logs.py` (delete `requests` older than 90 days; run as a Render cron job, schedule weekly). Add to `render.yaml` as `type: cron`.
- [ ] Add `scripts/smoke_test.py`: downloads one public sample URL per platform, exits non-zero on failure. Add a `.github/workflows/weekly-smoke.yml` scheduled workflow.
- [ ] Add a GitHub Actions CI workflow: `pip install`, `compileall`, `pytest`, on every push.
- **Gate:** CI green on `main`.

### Phase 6 — Release
- [ ] Create the Render Blueprint from `render.yaml`. Fill `sync: false` vars in the dashboard.
- [ ] Confirm the logs show `polling started` and no `409 conflict` (no other instance on the same token).
- [ ] Set Render alerts: web 5xx rate, service restarts, memory >80% (state and downloads share the instance RAM).
- [ ] Soft-launch with 20–50 users. Check `/admin stats` daily.
- **Gate:** 48 h with error rate under 20% and no worker restarts loop.

## 9. Open questions (owner must answer; do not guess)

| # | Question | Default used in code |
|---|---|---|
| Q1 | Max file size | 50 MB (`MAX_UPLOAD_MB`). Self-hosted Bot API (2 GB) is a later option. |
| Q2 | Hosting for worker | Render background worker (decided) |
| Q3 | Legal owner, takedown contact, terms text | `TERMS_URL` env var; copy in `messages.terms` |
| Q4 | YouTube length limit in v1 | None enforced yet. Add `MAX_YOUTUBE_SECONDS` if decided. |
| Q5 | Languages | English only. Khmer is requested in Phase 4. |
| Q6 | Douyin needs a fresh anonymous `s_v_web_id` cookie (yt-dlp `DouyinIE`) | **Decided 2026-12-19:** optional `DOUYIN_COOKIES_FILE` (Render Secret File). Unset = Douyin is `E-BLOCKED`. A stale file logs `douyin refused the request: cookie file rejected, refresh it`. |

## 10. Definition of done (for any task)

1. Code follows the module map. User text is in `messages.py`.
2. New behavior has a test. `pytest -q` and `compileall` pass.
3. No secrets, no shell calls, no media left on disk.
4. Logs use `extra=` fields, not string-formatted IDs.
5. Commit message follows Conventional Commits.
6. The change is reported with: what changed, how it was verified (command + result), and what is still open.
