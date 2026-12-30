"""Incrementally index assigned channels without holding a transaction over YouTube I/O."""

import logging
import time
from contextlib import closing
from itertools import islice

import db
import youtube
import youtube_catalog

_BATCH_SIZE = 48
_ASSIGNED = (
    "EXISTS (SELECT 1 FROM access WHERE access.channel_id = catalog_jobs.channel_id)"
)
_QUEUED = f"status = 'queued' AND {_ASSIGNED}"
_LOG = logging.getLogger("algonope.worker")


def recover(conn):
    """Requeue jobs interrupted by the previous worker (caller owns the worker lock)."""
    with conn:
        conn.execute(
            "UPDATE catalog_jobs SET status = 'queued' WHERE status = 'running'"
        )


def has_queued(conn):
    return (
        conn.execute(f"SELECT 1 FROM catalog_jobs WHERE {_QUEUED} LIMIT 1").fetchone()
        is not None
    )


def _claim(conn):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute(
            "SELECT channel_id, youtube_id, "
            "EXISTS (SELECT 1 FROM catalog WHERE catalog.channel_id = catalog_jobs.channel_id) AS has_rows "
            "FROM catalog_jobs JOIN channels ON channels.id = catalog_jobs.channel_id "
            f"WHERE {_QUEUED} ORDER BY updated, channel_id LIMIT 1"
        ).fetchone()
        if job is not None:
            conn.execute(
                "UPDATE catalog_jobs SET status = 'running' WHERE channel_id = ?",
                (job["channel_id"],),
            )
    return job


def _active(conn, channel_id):
    return (
        conn.execute(
            f"SELECT 1 FROM catalog_jobs WHERE channel_id = ? AND status = 'running' AND {_ASSIGNED}",
            (channel_id,),
        ).fetchone()
        is not None
    )


def _finish(conn, channel_id, status, error):
    conn.execute(
        "UPDATE catalog_jobs SET status = ?, updated = ?, error = ? WHERE channel_id = ?",
        (status, int(time.time()), error, channel_id),
    )


def _release(conn, channel_id):
    with conn:
        conn.execute(
            "UPDATE catalog_jobs SET status = 'queued' WHERE channel_id = ? AND status = 'running'",
            (channel_id,),
        )


def _record(conn, channel_id, replace, batch):
    with conn:
        if not replace:
            conn.execute("BEGIN IMMEDIATE")
        if not _active(conn, channel_id):
            return False
        if replace:
            conn.executemany(
                "INSERT INTO catalog_refresh(video_id, title, published, position) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(video_id) DO NOTHING",
                ((*entry, position) for position, entry in batch),
            )
        else:
            conn.executemany(
                "INSERT INTO catalog(channel_id, video_id, title, published, position) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(channel_id, video_id) DO NOTHING",
                ((channel_id, *entry, position) for position, entry in batch),
            )
    return True


def _index(conn, job, stopping):
    channel_id = job["channel_id"]
    # Initial results can be browsed as they arrive. Refreshes build a replacement
    # separately so a failed or interrupted refresh never damages the live catalog.
    replace = bool(job["has_rows"])
    if replace:
        conn.execute(
            "CREATE TEMP TABLE catalog_refresh (video_id TEXT PRIMARY KEY, "
            "title TEXT NOT NULL, published INTEGER NOT NULL, position INTEGER NOT NULL)"
        )
    entries = (
        youtube_catalog.uploads(job["youtube_id"])
        if stopping is None
        else youtube_catalog.uploads(job["youtube_id"], stopping=stopping)
    )
    try:
        ordered = enumerate(entries)
        while True:
            if (stopping is not None and stopping()) or not _active(conn, channel_id):
                return False
            batch = list(islice(ordered, _BATCH_SIZE))
            if stopping is not None and stopping():
                return False
            if batch and not _record(conn, channel_id, replace, batch):
                return False
            if len(batch) < _BATCH_SIZE:
                break
    finally:
        if close := getattr(entries, "close", None):
            close()

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if (stopping is not None and stopping()) or not _active(conn, channel_id):
            return False
        if replace:
            conn.execute("DELETE FROM catalog WHERE channel_id = ?", (channel_id,))
            conn.execute(
                "INSERT INTO catalog(channel_id, video_id, title, published, position) "
                "SELECT ?, video_id, title, published, position FROM catalog_refresh",
                (channel_id,),
            )
        _finish(conn, channel_id, "ready", None)
    return True


def run_next(*, stopping=None):
    """Run one queued job using a dedicated connection; return whether one was claimed."""
    if stopping is not None and stopping():
        return False
    with closing(db.connect()) as conn:
        job = _claim(conn)
        if job is None:
            return False
        channel_id = job["channel_id"]
        try:
            if _index(conn, job, stopping):
                return True
        except youtube.YouTubeError as exc:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                failed = (stopping is None or not stopping()) and _active(
                    conn, channel_id
                )
                if failed:
                    _finish(conn, channel_id, "failed", str(exc))
            if failed:
                _LOG.warning(
                    "catalog_index_failed channel_id=%d %s", channel_id, exc.diagnostic
                )
                return True
        _release(conn, channel_id)
        return True
