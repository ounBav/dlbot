"""Douyin: URL detection, safe short-link resolution, yt-dlp hand-off, metadata, bot and API flows.

All mocked: no request leaves the machine (httpx.MockTransport, a fake yt_dlp.YoutubeDL).
The live check against douyin.com is tests/test_douyin_live.py, skipped unless DOUYIN_LIVE=1.
"""

import os
from types import SimpleNamespace

import httpx
import pytest
from yt_dlp.utils import DownloadError as YtError

from app import douyin, downloader, handlers, messages, store, worker
from app.downloader import DownloadError, DownloadResult, MediaInfo, classify_error, classify_probe_error
from app.url_utils import detect_platform

VID = "7298145681699622182"
CANON = f"https://www.douyin.com/video/{VID}"
SHORT = "https://v.douyin.com/iRNBho6u/"


# --- detection and id parsing ----------------------------------------------------------------

@pytest.mark.parametrize("url,expected", [
    (CANON, "douyin"),
    ("https://douyin.com/video/1234567", "douyin"),
    (SHORT, "douyin"),
    (f"https://www.iesdouyin.com/share/video/{VID}/?region=CN", "douyin"),
    ("https://douyin.com.evil.example/video/1234567", None),   # look-alike host
    ("https://evildouyin.com/video/1234567", None),
    ("https://v.douyin.com.attacker.io/abc/", None),
])
def test_detect_platform(url, expected):
    assert detect_platform(url) == expected


@pytest.mark.parametrize("url,expected", [
    (CANON, VID),
    (f"{CANON}/", VID),
    (f"{CANON}?previous_page=app_code_link", VID),
    (f"https://www.iesdouyin.com/share/video/{VID}/?region=CN&mid=1", VID),
    (f"https://m.douyin.com/share/video/{VID}", VID),
    (f"https://www.douyin.com/discover?modal_id={VID}", VID),
    (f"https://www.douyin.com/user/MS4wLjABAAAA?modal_id={VID}", VID),
    (f"https://www.douyin.com/jingxuan?vid={VID}", VID),
    (f"https://www.douyin.com/note/{VID}", None),             # image post, not a video
    ("https://www.douyin.com/user/MS4wLjABAAAA", None),        # profile
    ("https://www.douyin.com/video/abc", None),                # non-numeric
    ("https://www.douyin.com/discover?modal_id=1;rm", None),
    (f"https://example.com/video/{VID}", None),                # not Douyin
    (SHORT, None),                                             # short links need resolving
])
def test_video_id(url, expected):
    assert douyin.video_id(url) == expected


# --- short link resolution (SSRF guard) ------------------------------------------------------

def _client(routes: dict[str, httpx.Response], seen: list | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        key = str(request.url)
        if key not in routes:
            raise AssertionError(f"unexpected request to {key}")
        return routes[key]
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def _redirect(location: str) -> httpx.Response:
    return httpx.Response(302, headers={"location": location})


def test_short_link_resolves_to_canonical_url_without_cookies():
    seen = []
    client = _client({SHORT: _redirect(f"https://www.iesdouyin.com/share/video/{VID}/?region=CN")}, seen)
    assert douyin.canonical_url(SHORT, client) == CANON
    assert [str(r.url) for r in seen] == [SHORT]                 # one hop, nothing else fetched
    assert "cookie" not in {k.lower() for k in seen[0].headers}


def test_short_link_without_trailing_slash_and_two_hops():
    client = _client({
        SHORT: _redirect("https://www.douyin.com/share/somewhere"),
        "https://www.douyin.com/share/somewhere": _redirect(f"/video/{VID}"),   # relative Location
    })
    assert douyin.canonical_url(SHORT.rstrip("/"), client) == CANON


@pytest.mark.parametrize("location", [
    "http://127.0.0.1/admin",                    # internal address
    "https://169.254.169.254/latest/meta-data",  # cloud metadata
    f"http://www.iesdouyin.com/share/video/{VID}/",  # plain http
    "https://douyin.com.evil.example/video/1234567",
    "file:///etc/passwd",
])
def test_short_link_redirect_off_allow_list_is_refused(location):
    seen = []
    client = _client({SHORT: _redirect(location)}, seen)
    with pytest.raises(DownloadError) as e:
        douyin.canonical_url(SHORT, client)
    assert e.value.code == "E-UNSUPPORTED"
    assert len(seen) == 1                        # the off-list Location is never requested


def test_short_link_to_a_non_video_and_redirect_loops_are_unsupported():
    user = "https://www.iesdouyin.com/share/user/MS4wLjABAAAA"
    with pytest.raises(DownloadError) as e:
        douyin.canonical_url(SHORT, _client({SHORT: _redirect(user), user: httpx.Response(200)}))
    assert e.value.code == "E-UNSUPPORTED"

    a, b = "https://www.douyin.com/a", "https://www.douyin.com/b"
    with pytest.raises(DownloadError) as e:
        douyin.canonical_url(SHORT, _client({SHORT: _redirect(a), a: _redirect(b), b: _redirect(a)}))
    assert e.value.code == "E-UNSUPPORTED"


def test_short_link_errors_map_to_codes():
    with pytest.raises(DownloadError) as e:
        douyin.canonical_url(SHORT, _client({SHORT: httpx.Response(404)}))
    assert e.value.code == "E-UNAVAILABLE"

    def offline(request):
        raise httpx.ConnectError("no route")
    with pytest.raises(DownloadError) as e:
        douyin.canonical_url(SHORT, httpx.Client(transport=httpx.MockTransport(offline)))
    assert e.value.code == "E-FAILED"


@pytest.mark.parametrize("url", [
    "https://v.douyin.com/../../etc/",
    "https://v.douyin.com/a/b/c",
    "https://v.douyin.com/",
    "https://www.douyin.com/note/123456789",
])
def test_bad_links_are_refused_before_any_request(url):
    with pytest.raises(DownloadError) as e:
        douyin.canonical_url(url, _client({}))   # _client raises on any request
    assert e.value.code == "E-UNSUPPORTED"


# --- downloader: yt-dlp hand-off, metadata, errors -------------------------------------------

DOUYIN_INFO = {
    "id": VID, "extractor_key": "Douyin", "title": "#夏日 小小水手", "description": "#夏日 小小水手",
    "uploader": "6897520xka", "channel": "杨超越", "duration": 19,
    "thumbnail": "https://p3-sign.douyinpic.com/x.jpeg",
    "formats": [{"height": 1920, "width": 1080, "vcodec": "h264"}, {"height": 1280, "width": 720, "vcodec": "h264"}],
}


class FakeYDL:
    info: dict = {}
    error: Exception | None = None
    urls: list = []
    opts: list = []

    def __init__(self, opts):
        FakeYDL.opts.append(opts)
        self.o = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=True):
        FakeYDL.urls.append(url)
        if FakeYDL.error:
            raise FakeYDL.error
        return dict(FakeYDL.info)

    def process_ie_result(self, info, download=True):
        with open(os.path.join(os.path.dirname(self.o["outtmpl"]), "media.mp4"), "wb") as fh:
            fh.write(b"12345")
        return info


@pytest.fixture
def ydl(monkeypatch):
    FakeYDL.info, FakeYDL.error, FakeYDL.urls, FakeYDL.opts = dict(DOUYIN_INFO), None, [], []
    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", FakeYDL)
    return FakeYDL


def test_probe_hands_yt_dlp_only_the_canonical_url_and_the_douyin_extractor(ydl):
    info = downloader.probe(f"https://www.douyin.com/discover?modal_id={VID}&foo=http://evil")
    assert ydl.urls == [CANON]
    assert ydl.opts[0]["allowed_extractors"] == ["douyin"]     # no generic-extractor fallback
    assert info == MediaInfo(title="#夏日 小小水手", uploader="杨超越", duration=19,
                             thumbnail="https://p3-sign.douyinpic.com/x.jpeg", has_video=True,
                             qualities=[360, 480, 720, 1080], video_id=VID, description="#夏日 小小水手")


def test_probe_short_link_is_resolved_before_yt_dlp(ydl, monkeypatch):
    monkeypatch.setattr(douyin, "resolve_short", lambda url, client=None: VID)
    downloader.probe(SHORT)
    assert ydl.urls == [CANON]


def test_probe_never_invents_missing_metadata(ydl):
    ydl.info = {"id": VID, "extractor_key": "Douyin", "title": "x", "formats": []}
    info = downloader.probe(CANON)
    assert info.description is None and info.uploader == "" and info.thumbnail is None
    assert info.duration == 0 and info.qualities == []


def test_other_platforms_keep_their_url_and_extractors(ydl):
    downloader.probe("https://youtu.be/x")
    assert ydl.urls == ["https://youtu.be/x"] and "allowed_extractors" not in ydl.opts[0]


def test_fresh_cookies_error_is_blocked_not_private_and_not_retried():
    text = "ERROR: [Douyin] 123: Fresh cookies (not necessarily logged in) are needed"
    assert classify_error(text) == "E-BLOCKED"
    assert classify_probe_error(text) == "E-BLOCKED"


@pytest.mark.parametrize("message,code", [
    ("ERROR: [Douyin] 1: Fresh cookies (not necessarily logged in) are needed", "E-BLOCKED"),
    ("ERROR: unable to download video data: HTTP Error 403: Forbidden", "E-FAILED"),   # retried
    ("ERROR: [Douyin] 1: Unsupported URL", "E-UNSUPPORTED"),
    ("ERROR: Unable to download webpage: <urlopen error timed out>", "E-FAILED"),
])
def test_download_maps_extractor_errors(ydl, tmp_path, message, code):
    ydl.error = YtError(message)
    with pytest.raises(DownloadError) as e:
        downloader.download(CANON, "video", str(tmp_path), 1000)
    assert e.value.code == code


def test_download_reports_metadata_before_the_media_download(ydl, tmp_path):
    seen = []
    res = downloader.download(CANON, "video", str(tmp_path), 1000,
                              on_info=lambda info: seen.append(info["id"]))
    assert seen == [VID] and res.size == 5 and ydl.urls == [CANON]

    def broken(info):
        raise RuntimeError("callback bug")
    assert downloader.download(CANON, "video", str(tmp_path), 1000, on_info=broken).size == 5


def test_download_bad_douyin_link_fails_before_yt_dlp(ydl, tmp_path):
    with pytest.raises(DownloadError) as e:
        downloader.download("https://www.douyin.com/note/123456789", "video", str(tmp_path), 1000)
    assert e.value.code == "E-UNSUPPORTED" and ydl.urls == []


# --- bot (chat flow) --------------------------------------------------------------------------

class FakeTg:
    def __init__(self):
        self.sent, self.edits, self.files = [], [], []

    def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))
        return {"message_id": len(self.sent)}

    def edit_message(self, chat_id, message_id, text):
        self.edits.append(text)

    def send_file(self, chat_id, fmt, path, caption):
        self.files.append((fmt, caption))
        return "FID"

    def answer_callback(self, *a):
        pass


@pytest.fixture
def bot(monkeypatch):
    store.reset()
    settings = SimpleNamespace(rate_per_minute=5, daily_download_limit=0, miniapp_url="", terms_url="",
                               admin_id_set=set())
    monkeypatch.setattr(handlers, "get_settings", lambda: settings)
    yield FakeTg()
    store.reset()


def _msg(text, user=10):
    return {"message": {"chat": {"id": user, "type": "private"}, "from": {"id": user}, "text": text}}


def test_bot_offers_the_existing_keyboard_for_a_douyin_link(bot):
    handlers.handle_update(_msg(f"看看这个 {SHORT} 复制此链接"), bot)
    _, text, keyboard = bot.sent[-1]
    assert text == messages.choose_format("Douyin")
    assert [b["callback_data"][:5] for b in keyboard["inline_keyboard"][0]] == ["dl|v|", "dl|a|"]
    token = keyboard["inline_keyboard"][0][0]["callback_data"].split("|")[2]
    assert store.load_request(token)["platform"] == "douyin"


def test_bot_tap_queues_a_douyin_job_without_network_on_the_poller(bot, monkeypatch):
    monkeypatch.setattr(douyin, "resolve_short", lambda *a, **k: pytest.fail("resolved on the poller"))
    handlers.handle_update(_msg(SHORT), bot)
    token = bot.sent[-1][2]["inline_keyboard"][0][0]["callback_data"].split("|")[2]
    handlers.handle_update({"callback_query": {"id": "c", "from": {"id": 10}, "data": f"dl|v|{token}",
                                               "message": {"chat": {"id": 10}, "message_id": 1}}}, bot)
    job = store.dequeue(timeout=0)
    assert job["platform"] == "douyin" and job["url"] == SHORT and bot.edits[-1] == messages.QUEUED


@pytest.fixture
def run(monkeypatch, tmp_path):
    settings = SimpleNamespace(temp_dir=str(tmp_path), max_upload_mb=50, max_job_attempts=3,
                               max_duration_sec=0, file_ttl_min=15)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker.time, "sleep", lambda s: None)
    store.reset()
    tg = FakeTg()

    def go(download, platform="douyin", url=CANON):
        monkeypatch.setattr(worker, "download", download)
        db_id = store.create_request(1, url, platform, "video")
        job = {"token": "t", "db_id": db_id, "fmt": "video", "url": url, "platform": platform,
               "user_id": 1, "chat_id": 1, "message_id": 2, "attempt": 1}
        worker.process(job, tg)
        return tg, db_id
    yield go
    store.reset()


def _ok_download(tmp_path, info=None):
    def fake(url, fmt, out_dir, max_bytes, **kw):
        kw["on_info"](info if info is not None else DOUYIN_INFO)
        path = os.path.join(out_dir, "media.mp4")
        with open(path, "wb") as fh:
            fh.write(b"video")
        return DownloadResult(path=path, title=DOUYIN_INFO["title"], duration=19, size=5)
    return fake


def test_worker_shows_douyin_metadata_then_delivers(run, tmp_path):
    tg, db_id = run(_ok_download(tmp_path))
    info_text = messages.downloading_info("#夏日 小小水手", "杨超越", "Douyin", 19)
    assert tg.edits == [messages.DOWNLOADING, info_text, messages.UPLOADING, messages.DONE]
    assert "杨超越" in info_text and "0:19" in info_text
    assert tg.files == [("video", messages.caption("#夏日 小小水手", "Douyin", 19))]
    assert store.recent_requests(1)[0]["status"] == "done"


def test_worker_keeps_existing_status_wording_for_other_platforms(run, tmp_path):
    tg, _ = run(_ok_download(tmp_path, {"title": "Clip", "uploader": "Ann"}),
                platform="youtube", url="https://youtu.be/x")
    assert tg.edits == [messages.DOWNLOADING, messages.UPLOADING, messages.DONE]


def test_worker_blocked_douyin_fails_once_with_a_clear_message(run):
    calls = []

    def blocked(*a, **k):
        calls.append(1)
        raise DownloadError("E-BLOCKED", "Fresh cookies (not necessarily logged in) are needed")
    tg, db_id = run(blocked)
    assert calls == [1] and store.dequeue(timeout=0) is None           # not re-enqueued: retrying can't help
    assert tg.edits[-1].startswith(messages.ERROR_TEXT["E-BLOCKED"])
    assert store.recent_requests(1)[0]["error_code"] == "E-BLOCKED"


def test_downloading_info_escapes_html_and_skips_missing_fields():
    assert messages.downloading_info("<b>x</b>", "", "Douyin", 0) == "⬇️ Downloading…\n<b>&lt;b&gt;x&lt;/b&gt;</b>\nDouyin"
    assert messages.downloading_info("", "A&B", "Douyin", 75) == "⬇️ Downloading…\nDouyin · A&amp;B · 1:15"


# --- Mini App API ------------------------------------------------------------------------------

from app import api  # noqa: E402

from .test_api import USER_ID, env  # noqa: E402,F401  (fixture)


def test_api_info_returns_douyin_preview(env, monkeypatch):
    client, _, _ = env
    calls = []

    def fake_probe(url, max_duration=0):
        calls.append(url)
        return MediaInfo(title="t", uploader="杨超越", duration=19, thumbnail=None, has_video=True,
                         qualities=[360, 480, 720, 1080], video_id=VID, description="d")
    monkeypatch.setattr(api, "probe", fake_probe)
    body = client.post("/api/info", json={"url": f"7.43 复制打开抖音 {SHORT} ABC:/"}).json()
    assert calls == [SHORT]
    assert body["platform"] == "douyin" and body["video_id"] == VID and body["description"] == "d"
    assert body["uploader"] == "杨超越"


def test_api_info_maps_blocked_douyin(env, monkeypatch):
    client, _, _ = env

    def blocked(url, max_duration=0):
        raise DownloadError("E-BLOCKED", "fresh cookies")
    monkeypatch.setattr(api, "probe", blocked)
    resp = client.post("/api/info", json={"url": CANON})
    assert resp.status_code == 422 and resp.json()["detail"]["code"] == "E-BLOCKED"


def test_api_douyin_download_is_queued_and_owned(env):
    client, state, _ = env
    resp = client.post("/api/downloads", json={"url": CANON, "format": "video", "quality": 720,
                                               "delivery": "device"})
    assert resp.status_code == 200
    job_id = resp.json()["id"]
    assert state["queue"][0]["platform"] == "douyin" and state["queue"][0]["quality"] == 720
    assert client.get(f"/api/downloads/{job_id}").json()["platform"] == "douyin"
    assert [j["id"] for j in client.get("/api/downloads").json()["items"]] == [job_id]

    from .test_webapp_auth import make_init_data
    import time
    other = {"Authorization": f"tma {make_init_data(auth_date=int(time.time()), user={'id': USER_ID + 1})}"}
    assert client.get(f"/api/downloads/{job_id}", headers=other).status_code == 404
    assert client.post(f"/api/downloads/{job_id}/cancel", headers=other).status_code == 404


def test_api_refuses_douyin_look_alikes(env):
    client, state, _ = env
    for junk in ("https://douyin.com.evil.example/video/123456789", "https://v.douyin.com.x.io/abc/"):
        resp = client.post("/api/downloads", json={"url": junk, "format": "video"})
        assert resp.status_code == 400 and resp.json()["detail"]["code"] == "E-UNSUPPORTED"
    assert state["queue"] == []


# --- optional DOUYIN_COOKIES_FILE ---------------------------------------------------------------

COOKIES = "# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tFALSE\t0\ts_v_web_id\tverify_SECRET\n"


@pytest.fixture
def cookies(monkeypatch, tmp_path):
    """Point the downloader at a cookie file and a temp dir; FakeYDL records what it was given."""
    jar = tmp_path / "douyin_cookies.txt"
    jar.write_text(COOKIES)
    work = tmp_path / "work"
    settings = SimpleNamespace(douyin_cookies_file=str(jar), temp_dir=str(work))
    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    seen = {}
    real_init = FakeYDL.__init__

    def init(self, opts):
        real_init(self, opts)
        path = opts.get("cookiefile")
        seen["path"] = path
        if path:
            seen["content"] = open(path).read()
            with open(path, "a") as fh:          # yt-dlp writes the jar back on close
                fh.write("# rewritten by yt-dlp\n")
    monkeypatch.setattr(FakeYDL, "__init__", init)
    return SimpleNamespace(jar=jar, work=work, seen=seen, settings=settings)


def test_douyin_gets_a_private_copy_of_the_cookie_file_deleted_afterwards(ydl, cookies):
    downloader.probe(CANON)
    path = cookies.seen["path"]
    assert path and path != str(cookies.jar) and os.path.basename(path).startswith("ck-")
    assert cookies.seen["content"] == COOKIES
    assert not os.path.exists(path)                       # copy removed
    assert cookies.jar.read_text() == COOKIES             # original never written


def test_download_uses_and_removes_the_cookie_copy(ydl, cookies, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    downloader.download(CANON, "video", str(out), 1000)
    assert cookies.seen["content"] == COOKIES and not os.path.exists(cookies.seen["path"])
    assert os.listdir(cookies.work) == []


def test_cookie_copy_is_removed_when_yt_dlp_fails(ydl, cookies, tmp_path):
    ydl.error = YtError("ERROR: [Douyin] 1: Fresh cookies (not necessarily logged in) are needed")
    with pytest.raises(DownloadError) as e:
        downloader.download(CANON, "video", str(tmp_path), 1000)
    assert e.value.code == "E-BLOCKED" and os.listdir(cookies.work) == []


def test_other_platforms_never_get_the_douyin_cookies(ydl, cookies):
    downloader.probe("https://youtu.be/x")
    assert cookies.seen["path"] is None and "cookiefile" not in ydl.opts[-1]


@pytest.mark.parametrize("problem", ["missing", "too_big", "unset"])
def test_unusable_cookie_file_falls_back_to_no_cookies(ydl, cookies, problem, caplog):
    if problem == "missing":
        cookies.settings.douyin_cookies_file = str(cookies.jar) + ".nope"
    elif problem == "too_big":
        cookies.jar.write_bytes(b"#" * (downloader.COOKIE_FILE_MAX_BYTES + 1))
    else:
        cookies.settings.douyin_cookies_file = "  "
    downloader.probe(CANON)
    assert "cookiefile" not in ydl.opts[-1] and ydl.urls == [CANON]
    assert "SECRET" not in caplog.text


def test_cookie_contents_never_reach_logs_or_errors(ydl, cookies, caplog):
    ydl.error = YtError("ERROR: [Douyin] 1: Fresh cookies (not necessarily logged in) are needed")
    with pytest.raises(DownloadError) as e:
        downloader.probe(CANON)
    assert "SECRET" not in str(e.value) and "SECRET" not in caplog.text
    assert "cookie file rejected" in caplog.text           # operator hint: refresh the file


def test_startup_cleanup_removes_leftover_cookie_copies(monkeypatch, tmp_path):
    (tmp_path / "ck-abc.txt").write_text(COOKIES)
    (tmp_path / "keep.txt").write_text("x")
    monkeypatch.setattr(worker, "get_settings", lambda: SimpleNamespace(temp_dir=str(tmp_path)))
    worker.clean_temp_dir()
    assert sorted(os.listdir(tmp_path)) == ["keep.txt"]
