"""Fetch optional Jellyfin artwork from public YouTube pages and image CDNs."""

import http.client
import io
import json
import re
import time
from urllib.parse import SplitResult, urljoin, urlsplit

from PIL import Image

_CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_INITIAL_DATA = re.compile(
    r"""(?:window\s*\[\s*["']ytInitialData["']\s*\]|\bytInitialData)\s*=\s*(?=\{)"""
)
_CHANNEL_HOST = "www.youtube.com"
_THUMB_HOST = "i.ytimg.com"
_CHANNEL_IMAGE_HOSTS = frozenset({"yt3.ggpht.com", "yt3.googleusercontent.com"})
_MAX_PAGE_BYTES = 4 * 1024 * 1024
_MAX_IMAGE_BYTES = 4 * 1024 * 1024
_MAX_PIXELS = 10_000_000
_MAX_EDGE = 1920
_MAX_IMAGE_ATTEMPTS = 3
_SOCKET_TIMEOUT = 4
_DOWNLOAD_TIMEOUT = 8


def _https_url(url: str, hosts: frozenset[str]) -> SplitResult | None:
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme == "https" and parts.netloc.lower() in hosts:
        return parts
    return None


def _download(
    url: str,
    hosts: frozenset[str],
    limit: int,
    *,
    follow_channel_redirect: bool = False,
) -> bytes | None:
    deadline = time.monotonic() + _DOWNLOAD_TIMEOUT
    try:
        for _ in range(2 if follow_channel_redirect else 1):
            parts = _https_url(url, hosts)
            remaining = deadline - time.monotonic()
            if parts is None or remaining <= 0:
                return None
            target = parts.path or "/"
            if parts.query:
                target += "?" + parts.query
            conn = http.client.HTTPSConnection(
                parts.netloc, timeout=min(remaining, _SOCKET_TIMEOUT)
            )
            try:
                conn.request("GET", target, headers={"User-Agent": "Mozilla/5.0"})
                with conn.getresponse() as response:
                    if follow_channel_redirect and response.status in (
                        301,
                        302,
                        303,
                        307,
                        308,
                    ):
                        location = response.getheader("Location")
                        if not location:
                            return None
                        url = urljoin(url, location)
                        continue
                    if response.status != 200 or (
                        response.length is not None and response.length > limit
                    ):
                        return None
                    body = io.BytesIO()
                    while body.tell() <= limit and time.monotonic() < deadline:
                        chunk = response.read1(min(65536, limit + 1 - body.tell()))
                        if not chunk:
                            return body.getvalue() if not response.length else None
                        body.write(chunk)
                    return None
            finally:
                conn.close()
    except (OSError, http.client.HTTPException, ValueError):
        return None
    return None


def _jpeg(url: str, hosts: frozenset[str]) -> bytes | None:
    data = _download(url, hosts, _MAX_IMAGE_BYTES)
    if not data:
        return None
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
            if image.width * image.height > _MAX_PIXELS:
                return None
            image.thumbnail((_MAX_EDGE, _MAX_EDGE), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            if image.mode == "RGB":
                image.save(output, "JPEG", quality=88)
            else:
                with image.convert("RGB") as rgb:
                    rgb.save(output, "JPEG", quality=88)
            if output.tell() <= _MAX_IMAGE_BYTES:
                return output.getvalue()
    except (
        OSError,
        SyntaxError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ):
        return None
    return None


def _at(data: object, *keys: str) -> object:
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _channel_image(*groups: object) -> bytes | None:
    attempted = set()
    for group in groups:
        if not isinstance(group, list):
            continue
        candidates = []
        for image in group:
            url = _at(image, "url")
            if not isinstance(url, str):
                continue
            if url.startswith("//"):
                url = "https:" + url
            if _https_url(url, _CHANNEL_IMAGE_HOSTS):
                width = _at(image, "width")
                width = width if type(width) is int and width > 0 else 0
                candidates.append((width, url))
        candidates.sort(key=lambda candidate: candidate[0], reverse=True)
        for _, url in candidates:
            if url in attempted:
                continue
            attempted.add(url)
            if (jpeg := _jpeg(url, _CHANNEL_IMAGE_HOSTS)) is not None:
                return jpeg
            if len(attempted) == _MAX_IMAGE_ATTEMPTS:
                return None
    return None


def _channel_data(youtube_id: str) -> object:
    page = _download(
        f"https://{_CHANNEL_HOST}/channel/{youtube_id}",
        frozenset({_CHANNEL_HOST}),
        _MAX_PAGE_BYTES,
        follow_channel_redirect=True,
    )
    if not page:
        return None
    html = page.decode("utf-8", errors="replace")
    match = _INITIAL_DATA.search(html)
    if match:
        try:
            return json.JSONDecoder().raw_decode(html, match.end())[0]
        except (ValueError, RecursionError):
            return None
    return None


def fetch(
    youtube_id: str, video_id: str, wanted: set[str] | None = None
) -> dict[str, bytes]:
    """Return whichever requested JPEGs are available; omit failures and absent art."""
    if wanted is None:
        wanted = {"poster", "fanart", "thumb"}
    result = {}
    if "thumb" in wanted and _VIDEO_ID.fullmatch(video_id):
        thumb = _jpeg(
            f"https://{_THUMB_HOST}/vi/{video_id}/hqdefault.jpg",
            frozenset({_THUMB_HOST}),
        )
        if thumb is not None:
            result["thumb"] = thumb
    if not (wanted & {"poster", "fanart"}) or not _CHANNEL_ID.fullmatch(youtube_id):
        return result

    data = _channel_data(youtube_id)
    header = _at(data, "header", "pageHeaderRenderer", "content", "pageHeaderViewModel")
    legacy = _at(data, "header", "c4TabbedHeaderRenderer")
    if "poster" in wanted:
        poster = _channel_image(
            _at(data, "metadata", "channelMetadataRenderer", "avatar", "thumbnails"),
            _at(
                header,
                "image",
                "decoratedAvatarViewModel",
                "avatar",
                "avatarViewModel",
                "image",
                "sources",
            ),
            _at(legacy, "avatar", "thumbnails"),
        )
        if poster is not None:
            result["poster"] = poster
    if "fanart" in wanted:
        fanart = _channel_image(
            _at(header, "banner", "imageBannerViewModel", "image", "sources"),
            _at(legacy, "banner", "thumbnails"),
            _at(legacy, "mobileBanner", "thumbnails"),
        )
        if fanart is not None:
            result["fanart"] = fanart
    return result
