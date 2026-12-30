"""Admin channel subscriptions and account assignments."""

from flask import Blueprint, abort, g, request

import youtube
from auth import admin_required
from db import get_db

bp = Blueprint("channels", __name__, url_prefix="/api/channels")

_CHANNELS = """
    SELECT c.*, j.status AS index_status, j.error AS index_error,
           (SELECT COUNT(*) FROM catalog WHERE channel_id = c.id) AS indexed_count
    FROM channels AS c LEFT JOIN catalog_jobs AS j ON j.channel_id = c.id
"""


def _body(*keys):
    data = request.get_json()
    if not isinstance(data, dict) or data.keys() != set(keys):
        abort(400, "Invalid channel request.")
    return data


def _user_ids(data, *, required=False):
    ids = data["user_ids"]
    if not isinstance(ids, list) or any(
        type(value) is not int or not 0 < value < 2**63 for value in ids
    ):
        abort(400, "Choose valid user accounts.")
    if required and not ids:
        abort(400, "Choose at least one user account.")
    return sorted(set(ids))


def _check_users(conn, user_ids):
    available = {row["id"] for row in conn.execute("SELECT id FROM users")}
    if any(user_id not in available for user_id in user_ids):
        abort(400, "One or more user accounts do not exist.")


def _assign(conn, channel_id, user_ids):
    conn.executemany(
        "INSERT INTO access(user_id, channel_id) VALUES (?, ?)",
        ((user_id, channel_id) for user_id in user_ids),
    )


def _channel(conn, channel_id):
    channel = dict(
        conn.execute(_CHANNELS + " WHERE c.id = ?", (channel_id,)).fetchone()
    )
    channel["user_ids"] = [
        row["user_id"]
        for row in conn.execute(
            "SELECT user_id FROM access WHERE channel_id = ? ORDER BY user_id",
            (channel_id,),
        )
    ]
    return channel


@bp.get("")
@admin_required
def list_channels():
    conn = get_db()
    with conn:
        # Reassigning a paused channel also queues a sync; read both together.
        conn.execute("BEGIN")
        channels = {
            row["id"]: {**row, "user_ids": []}
            for row in conn.execute(_CHANNELS + " ORDER BY c.name COLLATE NOCASE, c.id")
        }
        for row in conn.execute("SELECT channel_id, user_id FROM access ORDER BY user_id"):
            channels[row["channel_id"]]["user_ids"].append(row["user_id"])
    return {"channels": list(channels.values())}


@bp.post("")
@admin_required
def add_channel():
    data = _body("source", "user_ids")
    user_ids = _user_ids(data, required=True)
    source = data["source"]
    if not isinstance(source, str):
        g.error_code = "invalid_channel_source"
        abort(400, "Enter a YouTube channel ID, @handle, or channel URL.")
    conn = get_db()
    _check_users(conn, user_ids)
    try:
        youtube_id, name = youtube.resolve(source)
    except ValueError as exc:
        g.error_code = "invalid_channel_source"
        abort(400, str(exc))
    except youtube.Busy as exc:
        g.error_code = "extractor_busy"
        g.error_detail = getattr(exc, "diagnostic", None)
        abort(503, str(exc))
    except youtube.YouTubeError as exc:
        g.error_code = "extractor_failed"
        g.error_detail = getattr(exc, "diagnostic", None)
        abort(502, str(exc))
    with conn:
        row = conn.execute(
            "INSERT INTO channels(youtube_id, name) VALUES (?, ?) ON CONFLICT(youtube_id) DO NOTHING RETURNING id",
            (youtube_id, name),
        ).fetchone()
        if row is None:
            abort(409, "This channel is already subscribed.")
        _check_users(conn, user_ids)
        _assign(conn, row["id"], user_ids)
        conn.execute(
            "INSERT INTO catalog_jobs(channel_id, status, updated) VALUES (?, 'queued', unixepoch())",
            (row["id"],),
        )
        channel = _channel(conn, row["id"])
    return {"channel": channel}, 201


@bp.put("/<int:channel_id>")
@admin_required
def update_channel(channel_id):
    user_ids = set(_user_ids(_body("user_ids")))
    if channel_id >= 2**63:
        abort(404, "Channel not found.")
    conn = get_db()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute(
            "SELECT 1 FROM channels WHERE id = ?", (channel_id,)
        ).fetchone():
            abort(404, "Channel not found.")
        _check_users(conn, user_ids)
        previous = {
            row["user_id"]
            for row in conn.execute(
                "SELECT user_id FROM access WHERE channel_id = ?", (channel_id,)
            )
        }
        if user_ids and not previous:
            conn.execute(
                "UPDATE channels SET last_sync = 0 WHERE id = ?", (channel_id,)
            )
        conn.executemany(
            "DELETE FROM access WHERE channel_id = ? AND user_id = ?",
            ((channel_id, user_id) for user_id in previous - user_ids),
        )
        _assign(conn, channel_id, user_ids - previous)
        channel = _channel(conn, channel_id)
    return {"channel": channel}


@bp.post("/<int:channel_id>/sync")
@admin_required
def sync_channel(channel_id):
    _body()
    if channel_id >= 2**63:
        abort(404, "Channel not found.")
    conn = get_db()
    with conn:
        changed = conn.execute(
            "UPDATE channels SET last_sync = 0 WHERE id = ?", (channel_id,)
        ).rowcount
        if not changed:
            abort(404, "Channel not found.")
    return {}
