"""LIVE Douyin checks: real network, real douyin.com. Skipped unless DOUYIN_LIVE=1.

    DOUYIN_LIVE=1 pytest -q tests/test_douyin_live.py -rs

Set DOUYIN_COOKIES_FILE (see .env.example) to test with the Douyin session cookie; without it the
probe is expected to end in E-BLOCKED (reported as a skip). Optional: DOUYIN_LIVE_SHORT (a current v.douyin.com share link) and DOUYIN_LIVE_VIDEO (a public
https://www.douyin.com/video/<id> link). The automated suite (tests/test_douyin.py) never touches the
network; this file shows whether Douyin and the pinned yt-dlp still work from this machine's IP.
"""

import os

import pytest

from app import douyin, downloader
from app.downloader import DownloadError

pytestmark = pytest.mark.skipif(os.environ.get("DOUYIN_LIVE") != "1", reason="live Douyin test; set DOUYIN_LIVE=1")

SHORT = os.environ.get("DOUYIN_LIVE_SHORT", "https://v.douyin.com/iRNBho6u/")
VIDEO = os.environ.get("DOUYIN_LIVE_VIDEO", "https://www.douyin.com/video/6961737553342991651")


def test_live_short_link_resolves_to_a_video_id():
    url = douyin.canonical_url(SHORT)
    assert url.startswith("https://www.douyin.com/video/")


def test_live_probe_returns_metadata_or_a_known_refusal():
    """Passes when yt-dlp reads the video, or when Douyin refuses this server (E-BLOCKED, the
    expected result without a session cookie). Any other outcome means the extractor broke."""
    try:
        info = downloader.probe(VIDEO, timeout=60)
    except DownloadError as exc:
        assert exc.code == "E-BLOCKED", f"unexpected {exc.code}: {exc}"
        pytest.skip("Douyin refused this server (E-BLOCKED: needs a fresh s_v_web_id cookie)")
    assert info.video_id and info.title and info.has_video
