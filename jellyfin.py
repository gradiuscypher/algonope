"""Publish ready videos into the local Jellyfin TV library without copying media."""

import logging
import os
import re
import sqlite3
import stat
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from pathlib import Path

import artwork
import db

log = logging.getLogger(__name__)

_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f-\x9f]')
_RESERVED_NAME = re.compile(
    r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.IGNORECASE
)
_INVALID_XML = re.compile(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_EPISODE_NAME = re.compile(
    r"(?:S[0-9]+E(?P<number>[0-9]+) - )?[0-9]{4}-[0-9]{2}-[0-9]{2} - .+ "
    r"\[(?P<id>[A-Za-z0-9_-]{1,64})\](?:\.mp4|\.nfo|-thumb\.jpg)"
)


def _read_video(conn: sqlite3.Connection, video_id: str) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT v.id, v.channel_id, v.title, v.published, v.status, v.bytes, c.youtube_id,
               c.name AS channel_name, e.season, e.episode
        FROM videos AS v JOIN channels AS c ON c.id = v.channel_id
        LEFT JOIN jellyfin_episodes AS e ON e.video_id = v.id WHERE v.id = ?
        """,
        (video_id,),
    ).fetchone()


def _safe_fragment(text: str, byte_limit: int) -> str:
    text = " ".join(_UNSAFE_NAME.sub(" ", text).split()).strip(" .")
    text = text.encode()[:byte_limit].decode(errors="ignore").rstrip(" .")
    if _RESERVED_NAME.match(text):
        return "_" + text
    return text or "Untitled"


def _stat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _directory(path: Path, *, create: bool) -> bool:
    info = _stat(path)
    if info is None:
        if not create:
            return False
        path.mkdir()
        path.chmod(0o755)
    elif not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(path)
    return True


def _matching_shows(root: Path, youtube_id: str) -> Iterator[Path]:
    tag = f" [{youtube_id}]"
    with os.scandir(root) as dirs:
        for entry in dirs:
            if entry.name.endswith(tag) and entry.is_dir(follow_symlinks=False):
                yield root / entry.name


def _show_dir(row: sqlite3.Row, *, create: bool = False) -> Path | None:
    root = db.DOWNLOAD_DIR / "jellyfin"
    if not _directory(root, create=create):
        return None
    youtube_id = row["youtube_id"]
    target = root / f"{_safe_fragment(row['channel_name'], 80)} [{youtube_id}]"
    if (info := _stat(target)) is not None and stat.S_ISDIR(info.st_mode):
        return target
    # Keep the series and its cached artwork together if a channel is renamed.
    previous = min(_matching_shows(root, youtube_id), default=None)
    if previous is not None:
        return previous
    return target if create and _directory(target, create=True) else None


def _air_date(timestamp: int) -> date | None:
    if timestamp:
        try:
            return datetime.fromtimestamp(timestamp, UTC).date()
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    return None


def _highest_exported_number(show: Path, season: int) -> int:
    # A failed season correction can leave an old export with no reservation.
    prefix = f"S{season:02d}E"
    highest = 0
    with os.scandir(show) as entries:
        for entry in entries:
            if not entry.name.startswith(prefix) or not entry.name.endswith(".mp4"):
                continue
            match = _EPISODE_NAME.fullmatch(entry.name)
            if match and entry.is_file(follow_symlinks=False):
                number = match["number"]
                if len(number) <= 19 and (episode := int(number)) < 2**63 - 1:
                    highest = max(highest, episode)
    return highest


def _reserve_episode_number(
    conn: sqlite3.Connection, row: sqlite3.Row, show: Path, season: int
) -> None:
    # Publication holds BEGIN IMMEDIATE. Keep numbers reserved even after deletion.
    conn.execute(
        """
        INSERT INTO jellyfin_episodes(video_id, channel_id, season, episode)
        SELECT :video, :channel, :season, MAX(COALESCE(MAX(episode), 0), :exported) + 1
        FROM jellyfin_episodes WHERE channel_id = :channel AND season = :season
        ON CONFLICT(video_id) DO UPDATE SET season = excluded.season, episode = excluded.episode
        """,
        {
            "video": row["id"],
            "channel": row["channel_id"],
            "season": season,
            "exported": _highest_exported_number(show, season),
        },
    )


def _episode_path(
    show: Path, row: sqlite3.Row, aired: date | None, episode: int
) -> Path:
    day = aired.isoformat() if aired else "0000-00-00"
    number = f"S{aired.year if aired else 0:02d}E{episode:02d}"
    return (
        show
        / f"{number} - {day} - {_safe_fragment(row['title'], 120)} [{row['id']}].mp4"
    )


def _thumb_path(video: Path) -> Path:
    return video.with_name(video.stem + "-thumb.jpg")


def _art_paths(video: Path) -> dict[str, Path]:
    return {
        "poster": video.parent / "poster.jpg",
        "fanart": video.parent / "fanart.jpg",
        "thumb": _thumb_path(video),
    }


def _art_missing(path: Path) -> bool:
    info = _stat(path)
    return info is None or (stat.S_ISREG(info.st_mode) and info.st_size == 0)


def _write_file(target: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(
        dir=target.parent, prefix=".jellyfin-", delete=False
    ) as scratch:
        temp = Path(scratch.name)
        try:
            scratch.write(data)
            scratch.flush()
            os.fchmod(scratch.fileno(), 0o644)
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)


def _write_nfo(path: Path, kind: str, **fields: str) -> None:
    root = ET.Element(kind)
    for tag, value in fields.items():
        ET.SubElement(root, tag).text = _INVALID_XML.sub("", value)
    ET.SubElement(root, "lockdata").text = "true"
    _write_file(path, ET.tostring(root, encoding="utf-8", xml_declaration=True))


def _retire(show: Path, video_id: str, keep: Path | None = None) -> None:
    if keep is None:
        _pending_link(show, video_id).unlink(missing_ok=True)
    thumb = _thumb_path(keep) if keep is not None else None
    keep_names = {keep.name, keep.stem + ".nfo", thumb.name} if keep is not None else ()
    with os.scandir(show) as entries:
        for entry in entries:
            if entry.name in keep_names:
                continue
            match = _EPISODE_NAME.fullmatch(entry.name)
            if not (
                match
                and match["id"] == video_id
                and entry.is_file(follow_symlinks=False)
            ):
                continue
            path = show / entry.name
            if (
                thumb is not None
                and entry.name.endswith("-thumb.jpg")
                and entry.stat(follow_symlinks=False).st_size > 0
                and _art_missing(thumb)
            ):
                path.replace(thumb)
            else:
                path.unlink(missing_ok=True)


def _pending_link(show: Path, video_id: str) -> Path:
    return show / f".jellyfin-{video_id}.link"


@contextmanager
def _stage_link(
    source: Path, source_stat: os.stat_result, video: Path
) -> Iterator[None]:
    pending = _pending_link(video.parent, source.stem)
    # The SQLite writer lock excludes other publishers and deletion. A name tied
    # to the ID lets either reclaim a staged hardlink left by an interrupted run.
    pending.unlink(missing_ok=True)
    previous = _stat(video)
    if previous is not None:
        if not stat.S_ISREG(previous.st_mode):
            raise FileExistsError(video)
        if os.path.samestat(source_stat, previous):
            yield
            return
    os.link(source, pending, follow_symlinks=False)
    try:
        yield
        pending.replace(video)
    finally:
        pending.unlink(missing_ok=True)


def _valid_ids(row: sqlite3.Row) -> bool:
    return bool(_ID.fullmatch(row["id"]) and _ID.fullmatch(row["youtube_id"]))


def publish(video_id: str) -> Path | None:
    """Give a committed ready download its Jellyfin name, then fetch missing art."""
    stage = "read_video"
    try:
        with closing(db.connect()) as conn, conn:
            while True:
                stage = "read_video"
                conn.execute("BEGIN IMMEDIATE")
                row = _read_video(conn, video_id)
                if row is None or row["status"] != "ready":
                    return None
                if not _valid_ids(row):
                    log.warning(
                        "jellyfin_publish_failed stage=read_video cause=invalid_ids"
                    )
                    return None
                stage = "read_source"
                source = db.MEDIA / f"{video_id}.mp4"
                source_stat = source.lstat()
                if not stat.S_ISREG(source_stat.st_mode):
                    log.warning(
                        "jellyfin_publish_failed stage=read_source cause=not_regular_file"
                    )
                    return None
                if source_stat.st_size == 0 or source_stat.st_size != row["bytes"]:
                    log.warning(
                        "jellyfin_publish_failed stage=read_source cause=unexpected_size"
                    )
                    return None
                aired = _air_date(row["published"])
                season = aired.year if aired else 0
                stage = "prepare_show_dir"
                show = _show_dir(row, create=True)
                if row["season"] == season:
                    break
                stage = "reserve_episode_number"
                _reserve_episode_number(conn, row, show, season)
                # A crash after publishing the hardlink must not free its number.
                # Re-read the ready row under a new writer lock before exporting.
                conn.commit()

            episode = row["episode"]
            video = _episode_path(show, row, aired, episode)
            stage = "stage_episode"
            with _stage_link(source, source_stat, video):
                stage = "write_show_metadata"
                _write_nfo(
                    show / "tvshow.nfo",
                    "tvshow",
                    title=row["channel_name"],
                    sorttitle=row["channel_name"],
                    studio="YouTube",
                    website=f"https://www.youtube.com/channel/{row['youtube_id']}",
                )
                dates = {}
                if aired:
                    day = aired.isoformat()
                    dates = {"aired": day, "premiered": day, "year": str(aired.year)}
                stage = "write_episode_metadata"
                _write_nfo(
                    video.with_suffix(".nfo"),
                    "episodedetails",
                    title=row["title"],
                    season=str(season),
                    episode=str(episode),
                    website=f"https://www.youtube.com/watch?v={video_id}",
                    **dates,
                )
                stage = "link_episode"
            stage = "retire_old_episode"
            _retire(show, video_id, keep=video)
            stage = "finish_publication"
    except (OSError, sqlite3.Error) as exc:
        log.warning(
            "jellyfin_publish_failed stage=%s error_type=%s error_code=%s retry=manual_backfill",
            stage,
            type(exc).__name__,
            exc.errno
            if isinstance(exc, OSError)
            else getattr(exc, "sqlite_errorcode", None),
        )
        return None

    stage = "check_artwork"
    try:
        wanted = {key for key, path in _art_paths(video).items() if _art_missing(path)}
        if wanted:
            stage = "fetch_artwork"
            # Network I/O must not block storage deletion or other SQLite writers.
            images = artwork.fetch(row["youtube_id"], video_id, wanted)
            if images:
                stage = "publish_artwork"
                _publish_art(video_id, video, source_stat, images)
    except (OSError, sqlite3.Error) as exc:
        log.warning(
            "jellyfin_artwork_failed stage=%s error_type=%s error_code=%s retry=manual_backfill",
            stage,
            type(exc).__name__,
            exc.errno
            if isinstance(exc, OSError)
            else getattr(exc, "sqlite_errorcode", None),
        )
    return video


def _publish_art(
    video_id: str, video: Path, source_stat: os.stat_result, images: dict[str, bytes]
) -> None:
    with closing(db.connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _read_video(conn, video_id)
        if row is None or row["status"] != "ready" or not _valid_ids(row):
            return
        show = _show_dir(row)
        if (
            show is None
            or row["episode"] is None
            or _episode_path(show, row, _air_date(row["published"]), row["episode"])
            != video
        ):
            return
        linked = _stat(video)
        if linked is not None and os.path.samestat(source_stat, linked):
            _save_art(video, images)


def _save_art(video: Path, images: dict[str, bytes]) -> None:
    for key, path in _art_paths(video).items():
        if key in images:
            try:
                if _art_missing(path):
                    _write_file(path, images[key])
            except OSError as exc:
                log.warning(
                    "jellyfin_artwork_failed stage=write_artwork kind=%s error_type=%s "
                    "errno=%s retry=manual_backfill",
                    key,
                    type(exc).__name__,
                    exc.errno,
                )


def remove(conn: sqlite3.Connection, video_id: str) -> None:
    """Remove episode names in the caller's write transaction, before raw media."""
    row = _read_video(conn, video_id)
    root = db.DOWNLOAD_DIR / "jellyfin"
    if row is not None and _valid_ids(row) and _directory(root, create=False):
        for show in _matching_shows(root, row["youtube_id"]):
            _retire(show, video_id)


def backfill() -> int:
    """Republish existing ready downloads; return the number published."""
    with closing(db.connect()) as conn:
        ids = [
            row[0]
            for row in conn.execute(
                "SELECT id FROM videos WHERE status = 'ready' ORDER BY published, id"
            )
        ]
    return sum(publish(video_id) is not None for video_id in ids)


if __name__ == "__main__":
    db.init_db()
    print(f"Published {backfill()} ready videos to Jellyfin.")
