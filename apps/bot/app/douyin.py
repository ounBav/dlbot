"""Douyin (抖音) link handling: video id parsing, safe short-link resolution, canonical URL.

yt-dlp's Douyin extractor only accepts https://www.douyin.com/video/<id>. Users share other forms:

  https://v.douyin.com/<code>/                       short share link (302 to one of the below)
  https://www.iesdouyin.com/share/video/<id>/?...    mobile share page
  https://m.douyin.com/share/video/<id>              mobile web
  https://www.douyin.com/video/<id>                  desktop
  https://www.douyin.com/discover?modal_id=<id>      desktop feed/search/user page with a video open

Every form is reduced to the numeric video id and rebuilt as the canonical desktop URL, so yt-dlp
never sees a user-supplied Douyin URL (NFR-06). Short links are resolved here, not by yt-dlp:
the first request always goes to the fixed host v.douyin.com, redirects are followed by hand, and
every Location must be https on a Douyin host. No cookies are sent or kept, no body is read.

Douyin image posts (/note/<id>) and profiles are not videos: E-UNSUPPORTED.
"""

import logging
import re
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

from .downloader import DownloadError
from .url_utils import PLATFORM_HOSTS

log = logging.getLogger(__name__)

# Hosts a Douyin link may use, including every redirect hop of a short link (url_utils allow-list).
DOUYIN_HOSTS = frozenset(PLATFORM_HOSTS["douyin"])
SHORT_HOST = "v.douyin.com"
CANONICAL = "https://www.douyin.com/video/{id}"

_ID = r"\d{6,25}"
_PATH_ID = re.compile(rf"^/(?:share/)?video/({_ID})/?$")
_SHORT_PATH = re.compile(r"^/[A-Za-z0-9_-]{4,32}/?$")
_MAX_HOPS = 3
_TIMEOUT = httpx.Timeout(10.0)
# A plain mobile browser UA: v.douyin.com answers bots with an HTML page instead of a redirect.
_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
                   "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"),
    "Accept": "text/html,application/xhtml+xml",
}


def is_douyin(url: str) -> bool:
    try:
        return (urlsplit(url).hostname or "").lower() in DOUYIN_HOSTS
    except ValueError:
        return False


def video_id(url: str) -> str | None:
    """The numeric video id of a non-short Douyin URL, or None."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if (parts.hostname or "").lower() not in DOUYIN_HOSTS - {SHORT_HOST}:
        return None
    match = _PATH_ID.match(parts.path)
    if match:
        return match.group(1)
    # Desktop pages that open a video in a modal: /discover, /jingxuan, /user/<sec_uid>, /search/...
    for key in ("modal_id", "vid"):
        value = (parse_qs(parts.query).get(key) or [""])[0]
        if re.fullmatch(_ID, value):
            return value
    return None


def _open(client: httpx.Client, url: str) -> str | None:
    """One hop without following redirects. Returns the next absolute URL, or None if not a redirect."""
    with client.stream("GET", url) as resp:   # stream: the body is never read
        if resp.is_redirect:
            location = resp.headers.get("location") or ""
            return urljoin(url, location) if location else None
        if resp.status_code == 404:
            raise DownloadError("E-UNAVAILABLE", "short link not found")
        if resp.status_code >= 400:
            raise DownloadError("E-FAILED", f"short link HTTP {resp.status_code}")
        return None


def resolve_short(url: str, client: httpx.Client | None = None) -> str:
    """Follow a v.douyin.com share link to a video id. Raises DownloadError."""
    parts = urlsplit(url)
    if (parts.hostname or "").lower() != SHORT_HOST or not _SHORT_PATH.match(parts.path):
        raise DownloadError("E-UNSUPPORTED", "not a Douyin short link")
    current = f"https://{SHORT_HOST}{parts.path if parts.path.endswith('/') else parts.path + '/'}"
    own = client is None
    client = client or httpx.Client(follow_redirects=False, timeout=_TIMEOUT, headers=_HEADERS)
    try:
        for _ in range(_MAX_HOPS):
            try:
                nxt = _open(client, current)
            except httpx.HTTPError as exc:
                raise DownloadError("E-FAILED", f"short link: {type(exc).__name__}") from exc
            if nxt is None:
                break
            hop = urlsplit(nxt)
            # SSRF guard: never follow a redirect off Douyin or to plain http.
            if hop.scheme != "https" or (hop.hostname or "").lower() not in DOUYIN_HOSTS:
                log.info("douyin short link left the allow-list", extra={"code": "E-UNSUPPORTED"})
                raise DownloadError("E-UNSUPPORTED", "redirect outside Douyin")
            vid = video_id(nxt)
            if vid:
                return vid
            current = nxt
    finally:
        if own:
            client.close()
    raise DownloadError("E-UNSUPPORTED", "short link is not a video")


def canonical_url(url: str, client: httpx.Client | None = None) -> str:
    """https://www.douyin.com/video/<id> for any supported Douyin video link. Raises DownloadError."""
    vid = video_id(url)
    if vid is None and (urlsplit(url).hostname or "").lower() == SHORT_HOST:
        vid = resolve_short(url, client)
    if vid is None:
        raise DownloadError("E-UNSUPPORTED", "not a Douyin video link")
    return CANONICAL.format(id=vid)
