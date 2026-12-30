"""Cookieless YouTube channel discovery, RSS polling, and MP4 downloads."""

import errno
import fcntl
import json
import os
import re
import signal
import subprocess
import time
import unicodedata
from contextlib import contextmanager
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree

import db

CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com"}
_TABS = {
    "featured",
    "videos",
    "shorts",
    "streams",
    "playlists",
    "community",
    "about",
    "live",
}
_ROOT = "https://www.youtube.com"
_MAX_FEED_BYTES = 1024 * 1024
_FEED_TIMEOUT = 15
MAX_STREAM_BYTES = 512 * 1024 * 1024
_SIZE_REJECTION = re.compile(
    rb"(?m)^\r?\[download\] File is larger than max-filesize "
    rb"\(\d+ bytes > \d+ bytes\)\. Aborting\.\r?$"
)
_ATOM = "{http://www.w3.org/2005/Atom}"
_YT = "{http://www.youtube.com/xml/schemas/2015}"


class YouTubeError(Exception):
    """A public error with a separate, server-owned diagnostic for logs."""

    def __init__(
        self, message: str, *, diagnostic: str = "stage=youtube cause=unknown"
    ):
        super().__init__(message)
        self.diagnostic = diagnostic


class DiskFull(YouTubeError):
    """The extractor ran out of local storage."""


class Busy(YouTubeError):
    pass


def _channel_url(source: str) -> str:
    source = source.strip()
    if (
        not source
        or len(source) > 512
        or any(c.isspace() or ord(c) < 32 for c in source)
    ):
        raise ValueError("Enter a YouTube channel ID, @handle, or channel URL.")
    if CHANNEL_ID.fullmatch(source):
        return f"{_ROOT}/channel/{source}"
    if source.startswith("@"):
        parts = [source]
    else:
        parsed = urlsplit(source)
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.netloc.lower() not in _HOSTS
        ):
            raise ValueError("Enter a YouTube channel ID, @handle, or channel URL.")
        parts = [
            unquote(p, errors="strict")
            for p in parsed.path.removeprefix("/").removesuffix("/").split("/")
        ]
        if len(parts) > 1 and parts[-1] in _TABS:
            parts.pop()
    if len(parts) == 2 and parts[0] == "channel" and CHANNEL_ID.fullmatch(parts[1]):
        return f"{_ROOT}/channel/{parts[1]}"
    if (
        len(parts) == 2
        and parts[0] in {"c", "user"}
        and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", parts[1])
    ):
        return f"{_ROOT}/{parts[0]}/{parts[1]}"
    if len(parts) == 1 and parts[0].startswith("@"):
        handle = parts[0][1:]
        separators = "-_.·"
        if (
            1 <= len(handle) <= 30
            and handle[0] not in separators
            and handle[-1] not in separators
            and all(
                c in separators or unicodedata.category(c)[0] in "LNM" for c in handle
            )
        ):
            return f"{_ROOT}/@{quote(handle, safe='')}"
    raise ValueError("Enter a YouTube channel ID, @handle, or channel URL.")


@contextmanager
def extraction_slot(*, metadata: bool = False, recovery: bool = False):
    """Coordinate channel lookup separately from downloads and staging recovery."""
    name = ".youtube-channel.lock" if metadata else ".youtube.lock"
    mode = fcntl.LOCK_EX if metadata or recovery else fcntl.LOCK_SH
    with (db.DATA_DIR / name).open("a") as lock:
        try:
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            if metadata:
                message = "Algonope is already checking a channel. Try again shortly."
                operation = "channel_lookup"
            elif recovery:
                message = "Algonope cannot recover interrupted downloads while a download is active."
                operation = "recovery"
            else:
                message = (
                    "Algonope is recovering interrupted downloads. Try again shortly."
                )
                operation = "download"
            raise Busy(
                message,
                diagnostic=f"stage=extractor_lock cause=lock_held operation={operation}",
            ) from None
        yield lock


def _run(args: list[str], timeout: int, *, metadata: bool = False) -> bytes:
    with extraction_slot(metadata=metadata) as lock:
        try:
            proc = subprocess.Popen(
                [
                    "yt-dlp",
                    "--ignore-config",
                    "--no-cookies",
                    "--no-cookies-from-browser",
                    "--no-plugin-dirs",
                    "--no-js-runtimes",
                    "--js-runtimes",
                    "node",
                    "--no-color",
                    # The native HTTP downloader reports size rejection on stdout.
                    "--quiet" if metadata else "--no-quiet",
                    "--no-progress",
                    "--socket-timeout",
                    "15",
                    "--sleep-requests",
                    "1",
                    "--retries",
                    "2",
                    "--fragment-retries",
                    "2",
                    "--extractor-retries",
                    "1",
                    *args,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                pass_fds=(lock.fileno(),),
            )
        except FileNotFoundError:
            raise YouTubeError(
                "yt-dlp is not installed on the worker or web server.",
                diagnostic="stage=extractor_start cause=missing_executable source_type=FileNotFoundError",
            ) from None
        except OSError as exc:
            if not metadata and exc.errno in (errno.ENOSPC, errno.EDQUOT):
                raise
            raise YouTubeError(
                "Could not start yt-dlp.",
                diagnostic=(
                    f"stage=extractor_start cause=spawn_failed "
                    f"source_type={type(exc).__name__} errno={exc.errno}"
                ),
            ) from None
        try:
            output, stderr = proc.communicate(timeout=timeout)
        except BaseException as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            if isinstance(exc, subprocess.TimeoutExpired):
                raise YouTubeError(
                    "YouTube operation timed out.",
                    diagnostic=(
                        f"stage=extractor_run cause=timeout source_type=TimeoutExpired "
                        f"timeout_seconds={timeout} exit_code={proc.returncode}"
                    ),
                ) from None
            raise
    # yt-dlp output may contain URLs, local paths or untrusted titles. Never emit it.
    details = stderr.lower() if proc.returncode else b""
    if b"no space left on device" in details or b"disk quota exceeded" in details:
        raise DiskFull(
            "Not enough disk space to download this video.",
            diagnostic=f"stage=extractor_run cause=disk_full exit_code={proc.returncode}",
        )
    if not metadata and output and _SIZE_REJECTION.search(output):
        raise YouTubeError(
            "A video or audio stream exceeds the download size limit.",
            diagnostic=f"stage=extractor_run cause=size_limit exit_code={proc.returncode}",
        )
    if proc.returncode:
        if b"requested format is not available" in details:
            cause = "unsupported_format"
            message = (
                "YouTube did not offer compatible H.264 video and AAC audio "
                "within the download limits."
            )
        elif b"ffmpeg" in details:
            cause = "ffmpeg"
            message = "FFmpeg could not produce an MP4; check the FFmpeg installation."
        elif (
            b"sign in" in details
            or b"private video" in details
            or b"members-only" in details
        ):
            cause = "restricted_access"
            message = "YouTube requires sign-in or restricted access; the downloader uses no cookies."
        else:
            cause = "nonzero_exit"
            message = "YouTube extraction failed; verify the source and check for a yt-dlp update."
        raise YouTubeError(
            message,
            diagnostic=f"stage=extractor_run cause={cause} exit_code={proc.returncode}",
        )
    return output or b""


def resolve(source: str) -> tuple[str, str]:
    try:
        url = _channel_url(source)
    except ValueError:
        raise ValueError(
            "Enter a YouTube channel ID, @handle, or channel URL."
        ) from None
    output = _run(
        ["--flat-playlist", "--playlist-end", "1", "--dump-single-json", "--", url],
        45,
        metadata=True,
    )
    try:
        data = json.loads(output)
    except (ValueError, UnicodeError) as exc:
        raise YouTubeError(
            "YouTube did not return channel metadata.",
            diagnostic=f"stage=channel_metadata cause=invalid_json source_type={type(exc).__name__}",
        ) from None
    if isinstance(data, dict):
        channel_id = next(
            (
                value
                for key in ("channel_id", "uploader_id", "id")
                if isinstance(value := data.get(key), str)
                and CHANNEL_ID.fullmatch(value)
            ),
            None,
        )
        name = next(
            (
                value.strip()
                for key in ("channel", "uploader", "title")
                if isinstance(value := data.get(key), str) and value.strip()
            ),
            None,
        )
        if channel_id and name:
            return channel_id, name
    raise YouTubeError(
        "YouTube did not identify a channel at that address.",
        diagnostic="stage=channel_metadata cause=missing_channel_identity",
    )


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_FEED_OPENER = build_opener(_NoRedirect())


def feed(youtube_id: str) -> list[tuple[str, str, int]]:
    if not CHANNEL_ID.fullmatch(youtube_id):
        raise ValueError("Invalid YouTube channel ID.")
    request = Request(
        f"{_ROOT}/feeds/videos.xml?channel_id={youtube_id}",
        headers={"User-Agent": "Algonope/1.0", "Accept": "application/atom+xml"},
    )
    deadline = time.monotonic() + _FEED_TIMEOUT
    try:
        with _FEED_OPENER.open(request, timeout=_FEED_TIMEOUT) as response:
            payload = bytearray()
            while chunk := response.read1(65536):
                payload.extend(chunk)
                if len(payload) > _MAX_FEED_BYTES:
                    raise YouTubeError(
                        "YouTube's feed was too large.",
                        diagnostic=f"stage=feed_read cause=size_limit limit_bytes={_MAX_FEED_BYTES}",
                    )
                if time.monotonic() >= deadline:
                    raise YouTubeError(
                        "YouTube's feed timed out.",
                        diagnostic=f"stage=feed_read cause=timeout timeout_seconds={_FEED_TIMEOUT}",
                    )
    except HTTPError as exc:
        exc.close()
        raise YouTubeError(
            f"YouTube's feed is temporarily unavailable (HTTP {exc.code}).",
            diagnostic=f"stage=feed_fetch cause=http_error source_type=HTTPError status={exc.code}",
        ) from None
    except (URLError, OSError, HTTPException) as exc:
        source = exc.reason if isinstance(exc, URLError) else exc
        cause = "timeout" if isinstance(source, TimeoutError) else "transport_failed"
        raise YouTubeError(
            "Could not reach YouTube's feed.",
            diagnostic=f"stage=feed_fetch cause={cause} source_type={type(source).__name__}",
        ) from None
    try:
        text = payload.decode("utf-8-sig")
        if "<!DOCTYPE" in text or "<!ENTITY" in text:
            raise ValueError
        root = ElementTree.fromstring(text)
        if root.tag != f"{_ATOM}feed" or root.findtext(f"{_YT}channelId") not in (
            youtube_id,
            youtube_id[2:],
        ):
            raise ValueError
        entries = {}
        for entry in root.findall(f"{_ATOM}entry"):
            video_id = entry.findtext(f"{_YT}videoId", "")
            title = entry.findtext(f"{_ATOM}title", "").strip()
            published = datetime.fromisoformat(entry.findtext(f"{_ATOM}published", ""))
            if (
                not VIDEO_ID.fullmatch(video_id)
                or not title
                or published.tzinfo is None
                or entry.findtext(f"{_YT}channelId") != youtube_id
            ):
                raise ValueError
            entries[video_id] = (video_id, title, int(published.timestamp()))
    except (ElementTree.ParseError, ValueError, OverflowError) as exc:
        raise YouTubeError(
            "YouTube returned an invalid channel feed.",
            diagnostic=f"stage=feed_parse cause=invalid_feed source_type={type(exc).__name__}",
        ) from None
    return sorted(entries.values(), key=lambda entry: entry[2], reverse=True)


def upload_date_timestamp(value: object) -> int:
    """Convert yt-dlp's day-only YYYYMMDD metadata to midnight UTC."""
    if (
        not isinstance(value, str)
        or len(value) != 8
        or not value.isascii()
        or not value.isdecimal()
    ):
        return 0
    try:
        date = datetime.strptime(value, "%Y%m%d").replace(tzinfo=UTC)
    except ValueError:
        return 0
    return max(0, int(date.timestamp()))


def download(video_id: str, path: Path) -> int:
    if not VIDEO_ID.fullmatch(video_id):
        raise ValueError("Invalid YouTube video ID.")
    # Skip streams known to exceed the cap, leaving unknown sizes for the downloader.
    video = "bv[ext=mp4][vcodec^=avc1][height<=720]"
    audio = "ba[ext=m4a][acodec^=mp4a.40.2]"
    combined = "b[ext=mp4][vcodec^=avc1][acodec^=mp4a.40.2][height<=720]"
    fits = f"[filesize<=?{MAX_STREAM_BYTES}]"
    # The worker gives each download its own private staging directory.
    date_path = path.with_suffix(".upload-date")
    try:
        _run(
            [
                "--no-playlist",
                "--no-continue",
                "--abort-on-unavailable-fragments",
                "--sleep-interval",
                "3",
                "--max-sleep-interval",
                "6",
                "--max-filesize",
                str(MAX_STREAM_BYTES),
                "--format",
                f"{video}{fits}+{audio}{fits}/{combined}{fits}",
                "--merge-output-format",
                "mp4",
                "--postprocessor-args",
                "Merger+ffmpeg_o:-movflags +faststart",
                "--output",
                str(path.resolve()).replace("%", "%%"),
                "--no-simulate",
                "--print-to-file",
                "after_move:%(upload_date)s",
                str(date_path.resolve()).replace("%", "%%"),
                "--",
                f"{_ROOT}/watch?v={video_id}",
            ],
            900,
        )
        if not path.is_file() or (size := path.stat().st_size) == 0:
            raise YouTubeError(
                "No MP4 was downloaded.",
                diagnostic="stage=verify_mp4 cause=missing_or_empty_output exit_code=0",
            )
        if size > 2 * MAX_STREAM_BYTES:
            raise YouTubeError(
                "The downloaded MP4 exceeds the combined download size limit.",
                diagnostic=f"stage=verify_mp4 cause=size_limit output_bytes={size} exit_code=0",
            )
        try:
            with date_path.open(encoding="ascii", errors="replace") as metadata:
                return upload_date_timestamp(metadata.read(10).rstrip("\r\n"))
        except FileNotFoundError:
            return 0
    finally:
        date_path.unlink(missing_ok=True)
