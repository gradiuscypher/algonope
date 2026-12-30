import math
import os
import sqlite3
from time import time

from flask import Blueprint, abort, request

from auth import admin_required
from db import get_db

bp = Blueprint("settings", __name__, url_prefix="/api")
MAX_DOWNLOADS = 4
DEFAULT_COOLDOWN = int(os.environ.get("WORKER_INTERVAL_SECONDS", "900"))
if not 0 <= DEFAULT_COOLDOWN <= 86400:
    raise ValueError("WORKER_INTERVAL_SECONDS must be between 0 and 86400.")
BUSY_DELAY = 15


def download_limits(conn: sqlite3.Connection) -> tuple[int, int]:
    row = conn.execute(
        "SELECT max_downloads, COALESCE(cooldown_seconds, ?) FROM settings WHERE id = 1",
        (DEFAULT_COOLDOWN,),
    ).fetchone()
    return row[0], row[1]


def _settings(conn):
    limit, cooldown = download_limits(conn)
    return {"max_downloads": limit, "cooldown_seconds": cooldown}


@bp.get("/settings")
@admin_required
def get_settings():
    return _settings(get_db())


@bp.put("/settings")
@admin_required
def put_settings():
    body = request.get_json()
    value = body.get("max_downloads")
    if type(value) is not int or not 1 <= value <= MAX_DOWNLOADS:
        abort(400, f"Maximum downloads must be an integer from 1 to {MAX_DOWNLOADS}.")
    cooldown = body.get("cooldown_seconds")
    if "cooldown_seconds" in body and (
        type(cooldown) is not int or not 0 <= cooldown <= 86400
    ):
        abort(400, "Cooldown must be a whole number of seconds from 0 to 86400.")
    conn = get_db()
    with conn:
        conn.execute(
            "UPDATE settings SET max_downloads = ?, cooldown_seconds = COALESCE(?, cooldown_seconds) WHERE id = 1",
            (value, cooldown),
        )
        return _settings(conn)


@bp.get("/queue")
@admin_required
def queue_status():
    conn = get_db()
    with conn:
        conn.execute("BEGIN")
        counts = dict(
            conn.execute(
                """
            SELECT COUNT(*) FILTER (WHERE status = 'pending') AS pending,
                   COUNT(*) FILTER (WHERE status = 'pending' AND attempts > 0) AS retrying,
                   COUNT(*) FILTER (
                       WHERE status = 'downloading'
                         AND EXISTS (SELECT 1 FROM download_active WHERE video_id = v.id)
                   ) AS downloading,
                   COUNT(*) FILTER (WHERE status = 'failed') AS failed
            FROM videos AS v
            WHERE status IN ('pending', 'downloading', 'failed')
              AND EXISTS (SELECT 1 FROM access WHERE channel_id = v.channel_id)
            """
            ).fetchone()
        )
        counts.update(next_in_seconds=None, low_disk=False)
        if not counts["pending"]:
            return counts
        if conn.execute("SELECT 1 FROM download_blocked").fetchone():
            counts["low_disk"] = True
            return counts
        limit, cooldown = download_limits(conn)
        active = {row[0] for row in conn.execute("SELECT slot FROM download_active")}
        if len(active) >= limit:
            return counts
        deadlines = {
            row["slot"]: row["finished_at"] + (BUSY_DELAY if row["busy"] else cooldown)
            for row in conn.execute(
                "SELECT slot, finished_at, busy FROM download_slots"
            )
        }
        earliest = min(
            deadlines.get(slot, 0) for slot in range(limit) if slot not in active
        )
        counts["next_in_seconds"] = max(0, math.ceil(earliest - time()))
        return counts
