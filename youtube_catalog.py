"""Metadata-only enumeration of a channel's long-form uploads tab."""

import time
from collections.abc import Callable, Iterable, Iterator

from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube import YoutubeTabIE
from yt_dlp.utils import DownloadError, ExtractorError, traverse_obj

from youtube import CHANNEL_ID, VIDEO_ID, YouTubeError, upload_date_timestamp

_ROOT = "https://www.youtube.com"
_MAX_TIMESTAMP = 253402300799  # End of year 9999 UTC.
_UNAVAILABLE_TITLES = {"[private video]", "[deleted video]", "[unavailable video]"}


class _SilentLogger:
    # Never emit yt-dlp messages; they can contain URLs, titles, and tokens.
    def debug(self, _message):
        pass

    warning = error = debug


class _Cancelled(Exception):
    pass


def _check_stop(stopping: Callable[[], bool] | None) -> None:
    if stopping is not None and stopping():
        raise _Cancelled


def _continuation_items(response):
    # Match the response paths used by the pinned tab extractor.
    return traverse_obj(
        response,
        (
            ("onResponseReceivedActions", "onResponseReceivedEndpoints"),
            ...,
            "appendContinuationItemsAction",
            "continuationItems",
        ),
        "continuationContents",
        get_all=False,
    )


def _has_uploads_page(response):
    items = _continuation_items(response)
    if isinstance(items, list):
        return True
    if not isinstance(items, dict):
        return False
    # For legacy responses, yt-dlp needs both a supported renderer key and
    # its item list. An unrelated container is not the end of the uploads.
    if "gridContinuation" in items and isinstance(items.get("items"), list):
        return True
    return isinstance(items.get("contents"), list) and any(
        key in items
        for key in (
            "itemSectionContinuation",
            "sectionListContinuation",
            "playlistVideoListContinuation",
        )
    )


class _UploadsTabIE(YoutubeTabIE):
    def __init__(self, stopping: Callable[[], bool] | None):
        super().__init__()
        self._stopping = stopping

    def _request_webpage(self, *args, **kwargs):
        _check_stop(self._stopping)
        return super()._request_webpage(*args, **kwargs)

    def _extract_from_tabs(self, item_id, ytcfg, data, tabs):
        tab = self._extract_selected_tab(tabs)
        if self._extract_tab_id_and_name(tab)[0] != "videos":
            raise ExtractorError(
                "The requested uploads tab was not returned.", expected=True
            )
        return super()._extract_from_tabs(item_id, ytcfg, data, tabs)

    def _extract_from_playlist(self, *args, **kwargs):
        raise ExtractorError(
            "The requested uploads tab was not returned.", expected=True
        )

    def _shelf_entries(self, shelf_renderer, skip_channels=False):
        # Only index the tab's video grid, not embedded recommendation shelves.
        return ()

    def _entries(self, *args, **kwargs):
        try:
            yield from super()._entries(*args, **kwargs)
        except (AttributeError, KeyError, TypeError):
            # The decoder can raise raw lookup/type errors on malformed renderers.
            raise ExtractorError(
                "YouTube returned malformed upload entries.", expected=True
            ) from None

    def _extract_response(self, item_id, query, *args, **kwargs):
        if "continuation" not in query:
            return super()._extract_response(item_id, query, *args, **kwargs)
        # Let yt-dlp retry incomplete pages before giving up.
        kwargs["check_get_keys"] = ({_has_uploads_page},)
        response = super()._extract_response(item_id, query, *args, **kwargs)
        items = _continuation_items(response)
        if isinstance(items, list):
            # yt-dlp dispatches by the first item. A shelf is not an uploads
            # renderer; leaving it there silently drops the rest of the page.
            first = 0
            while (
                first < len(items)
                and isinstance(items[first], dict)
                and isinstance(items[first].get("richSectionRenderer"), dict)
            ):
                first += 1
            if first:
                del items[:first]
        return response

    def write_debug(self, message, *args, **kwargs):
        # The pinned extractor otherwise treats a repeated token as a clean EOF.
        if message.startswith("Detected YouTube feed looping"):
            raise ExtractorError("YouTube repeated an uploads page.", expected=True)
        super().write_debug(message, *args, **kwargs)


def _video(entry: object, youtube_id: str) -> tuple[str, str, int] | None:
    if not isinstance(entry, dict) or entry.get("_type") != "url":
        return None
    video_id, title = entry.get("id"), entry.get("title")
    if (
        not isinstance(video_id, str)
        or not VIDEO_ID.fullmatch(video_id)
        or entry.get("url") != f"{_ROOT}/watch?v={video_id}"
        or entry.get("ie_key") not in (None, "Youtube")
        or entry.get("channel_id") not in (None, youtube_id)
        or entry.get("availability") not in (None, "public", "unlisted")
        or entry.get("live_status") in ("is_live", "is_upcoming", "post_live")
        or entry.get("is_live") is True
        or entry.get("is_upcoming") is True
        or not isinstance(title, str)
    ):
        return None
    title = title.strip()
    if not title or (title[0] == "[" and title.casefold() in _UNAVAILABLE_TITLES):
        return None
    owner = entry.get("uploader_id")
    if isinstance(owner, str) and CHANNEL_ID.fullmatch(owner) and owner != youtube_id:
        return None
    timestamp = entry.get("timestamp")
    if type(timestamp) is int and 0 < timestamp <= _MAX_TIMESTAMP:
        return video_id, title, timestamp
    date = upload_date_timestamp(entry.get("upload_date"))
    release = entry.get("release_timestamp")
    if not date and type(release) is int and 0 < release <= time.time():
        date = release
    return video_id, title, date


def uploads(
    youtube_id: str, *, stopping: Callable[[], bool] | None = None
) -> Iterator[tuple[str, str, int]]:
    """Yield valid uploads in YouTube's playlist order without probing videos."""
    if not CHANNEL_ID.fullmatch(youtube_id):
        raise ValueError("Invalid YouTube channel ID.")
    url = f"{_ROOT}/channel/{youtube_id}/videos"
    options = {
        "quiet": True,
        "logger": _SilentLogger(),
        "cachedir": False,
        "skip_download": True,
        "ignoreerrors": False,
        "socket_timeout": 10,
        "sleep_interval_requests": 1,
        "extractor_retries": 1,
        "compat_opts": {"no-youtube-unavailable-videos"},
        "extractor_args": {"youtube": {"raise_incomplete_data": ["true"]}},
    }
    cause = "extract_failed"
    try:
        _check_stop(stopping)
        with YoutubeDL(options, auto_init=False) as ydl:
            ydl.add_info_extractor(_UploadsTabIE(stopping))
            # Even lazy_playlist buffers entries when processing. A raw result
            # leaves the page generator intact and never follows nested URLs.
            playlist = ydl.extract_info(url, download=False, process=False)
            entries = playlist.get("entries") if isinstance(playlist, dict) else None
            if (
                not isinstance(playlist, dict)
                or playlist.get("_type") != "playlist"
                or playlist.get("id") != youtube_id
                or playlist.get("channel_id") != youtube_id
                or playlist.get("webpage_url") != url
                or not isinstance(entries, Iterable)
                or isinstance(entries, (str, bytes, dict))
            ):
                raise YouTubeError(
                    "YouTube did not return the requested channel's uploads.",
                    diagnostic="stage=catalog_extract cause=invalid_uploads_playlist",
                )
            cause = "continuation_failed"
            for entry in entries:
                _check_stop(stopping)
                if video := _video(entry, youtube_id):
                    yield video
    except _Cancelled:
        return
    except (DownloadError, ExtractorError, OSError) as exc:
        raise YouTubeError(
            "Could not finish reading this channel's uploads from YouTube.",
            diagnostic=f"stage=catalog_extract cause={cause} source_type={type(exc).__name__}",
        ) from None
