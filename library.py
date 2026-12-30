import math
import shutil
import time

from flask import Blueprint, abort, current_app, g, request, send_file, url_for
from itsdangerous import BadData, URLSafeTimedSerializer

import db
import jellyfin
from auth import admin_required, login_required

bp = Blueprint("library", __name__, url_prefix="/api")
CAST_MAX_AGE = 12 * 60 * 60

_VIDEO_FIELDS = """
    v.id, v.title, v.published, v.channel_id, c.name AS channel_name, v.bytes,
    COALESCE(p.position, 0) AS position, COALESCE(p.duration, 0) AS duration,
    COALESCE(p.watched, 0) AS watched, COALESCE(p.updated, 0) AS updated
"""


@bp.get("/library")
@login_required
def library():
    conn = db.get_db()
    user_id = g.user["id"]
    channels = conn.execute(
        """
        SELECT c.id, c.name, COALESCE(p.playback_rate, 1.0) AS playback_rate
        FROM access AS a JOIN channels AS c ON c.id = a.channel_id
        LEFT JOIN channel_preferences AS p
            ON p.user_id = a.user_id AND p.channel_id = a.channel_id
        WHERE a.user_id = ?
        ORDER BY c.name COLLATE NOCASE, c.id
        """,
        (user_id,),
    )
    videos = conn.execute(
        f"""
        SELECT {_VIDEO_FIELDS}
        FROM access AS a
        JOIN channels AS c ON c.id = a.channel_id
        JOIN videos AS v ON v.channel_id = a.channel_id
        LEFT JOIN progress AS p ON p.video_id = v.id AND p.user_id = a.user_id
        WHERE a.user_id = ? AND v.status = 'ready'
        ORDER BY v.published DESC, v.id
        """,
        (user_id,),
    )
    return {
        "channels": [dict(row) for row in channels],
        "videos": [dict(row) for row in videos],
    }


@bp.put("/channels/<int:channel_id>/playback-rate")
@login_required
def set_playback_rate(channel_id):
    body = request.get_json()
    rate = body.get("playback_rate") if isinstance(body, dict) else None
    if type(rate) not in (int, float) or not 0.25 <= rate <= 2:
        abort(400, "Playback rate must be a number between 0.25 and 2.")
    if channel_id >= 2**63:
        abort(404, "Channel not found.")
    conn = db.get_db()
    with conn:
        result = conn.execute(
            """
            INSERT INTO channel_preferences (user_id, channel_id, playback_rate)
            SELECT user_id, channel_id, ?
            FROM access
            WHERE user_id = ? AND channel_id = ?
            ON CONFLICT (user_id, channel_id) DO UPDATE SET
                playback_rate = excluded.playback_rate
            """,
            (rate, g.user["id"], channel_id),
        )
        if not result.rowcount:
            abort(404, "Channel not found.")
    return {"playback_rate": rate}


def _seconds(value):
    if type(value) not in (int, float) or value < 0:
        abort(400, "Position and duration must be finite nonnegative numbers.")
    try:
        seconds = float(value)
    except OverflowError:
        abort(400, "Position and duration must be finite nonnegative numbers.")
    if not math.isfinite(seconds):
        abort(400, "Position and duration must be finite nonnegative numbers.")
    return seconds


@bp.post("/videos/<video_id>/progress")
@login_required
def progress(video_id):
    body = request.get_json()
    if not isinstance(body, dict) or type(body.get("watched")) is not bool:
        abort(400, "Expected position, duration, and a boolean watched flag.")
    position = _seconds(body.get("position"))
    duration = _seconds(body.get("duration"))
    conn = db.get_db()
    with conn:
        result = conn.execute(
            """
            INSERT INTO progress (user_id, video_id, position, duration, watched, updated)
            SELECT a.user_id, v.id, ?, ?, ?, ?
            FROM videos AS v JOIN access AS a ON a.channel_id = v.channel_id
            WHERE v.id = ? AND v.status = 'ready' AND a.user_id = ?
            ON CONFLICT (user_id, video_id) DO UPDATE SET
                position = excluded.position, duration = excluded.duration,
                watched = excluded.watched, updated = excluded.updated
            """,
            (
                position,
                duration,
                int(body["watched"]),
                int(time.time()),
                video_id,
                g.user["id"],
            ),
        )
        if not result.rowcount:
            abort(404, "Video not found.")
    return {}


def _require_ready_video(video_id, user_id, version):
    if (
        db.get_db()
        .execute(
            """
        SELECT 1 FROM videos AS v
        JOIN access AS a ON a.channel_id = v.channel_id
        JOIN users AS u ON u.id = a.user_id
        WHERE v.id = ? AND v.status = 'ready' AND u.id = ? AND u.version = ?
        """,
            (video_id, user_id, version),
        )
        .fetchone()
        is None
    ):
        abort(404, "Video not found.")


def _media_path(video_id):
    return db.MEDIA.resolve() / f"{video_id}.mp4"


def _send_video(video_id):
    try:
        response = send_file(
            _media_path(video_id), mimetype="video/mp4", conditional=True
        )
    except FileNotFoundError:
        abort(404, "Video not found.")
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Accept-Ranges"] = "bytes"
    return response


@bp.get("/videos/<video_id>/stream")
@login_required
def stream(video_id):
    _require_ready_video(video_id, g.user["id"], g.user["version"])
    return _send_video(video_id)


def _cast_serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="algonope-cast-video")


@bp.post("/videos/<video_id>/cast")
@login_required
def cast(video_id):
    user_id, version = g.user["id"], g.user["version"]
    _require_ready_video(video_id, user_id, version)
    token = _cast_serializer().dumps([video_id, user_id, version])
    return {"url": url_for(".cast_stream", video_id=video_id, token=token)}


@bp.route("/videos/<video_id>/cast/<token>", methods=["GET", "HEAD", "OPTIONS"])
def cast_stream(video_id, token):
    if request.method == "OPTIONS":
        return "", 204
    try:
        signed_id, user_id, version = _cast_serializer().loads(
            token, max_age=CAST_MAX_AGE
        )
    except BadData:
        abort(404, "Video not found.")
    if signed_id != video_id:
        abort(404, "Video not found.")
    _require_ready_video(video_id, user_id, version)
    return _send_video(video_id)


@bp.after_request
def _receiver_headers(response):
    if request.endpoint == "library.cast_stream":
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, HEAD, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = (
            "Range, If-Range, If-None-Match, If-Modified-Since"
        )
        response.headers["Access-Control-Expose-Headers"] = (
            "Accept-Ranges, Content-Length, Content-Range"
        )
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


@bp.get("/storage")
@admin_required
def storage():
    rows = db.get_db().execute(
        f"""
        SELECT {_VIDEO_FIELDS}, v.display_status AS status, v.error
        FROM download_states AS v JOIN channels AS c ON c.id = v.channel_id
        LEFT JOIN progress AS p ON p.video_id = v.id AND p.user_id = ?
        WHERE v.status != 'deleted'
        ORDER BY v.published DESC, v.id
        """,
        (g.user["id"],),
    )
    videos = [dict(row) for row in rows]
    disk = shutil.disk_usage(db.MEDIA)
    return {
        "total": disk.total,
        "free": disk.free,
        "used": sum(video["bytes"] for video in videos),
        "videos": videos,
    }


@bp.post("/storage/retry")
@admin_required
def retry_storage():
    video_id = request.get_json().get("video_id")
    if not isinstance(video_id, str) or not video_id:
        abort(400, "Choose a video to retry.")
    conn = db.get_db()
    with conn:
        if not db.retry_download(conn, video_id):
            abort(409, "Only failed downloads can be retried. Refresh storage.")
    return {"status": "pending"}


@bp.post("/storage/delete")
@admin_required
def delete_storage():
    body = request.get_json()
    ids = body.get("ids") if isinstance(body, dict) else None
    if not isinstance(ids, list) or any(
        not isinstance(id_, str) or not id_ for id_ in ids
    ):
        abort(400, "Expected a list of video IDs.")
    if not ids:
        return {}

    conn = db.get_db()
    failure = None
    with conn:
        # Serialize the eligibility check and unlink with worker claims and publication.
        conn.execute("BEGIN IMMEDIATE")
        deletable = []
        for video_id in dict.fromkeys(ids):
            row = conn.execute(
                "SELECT status FROM videos WHERE id = ?", (video_id,)
            ).fetchone()
            if row is None or row["status"] == "deleted":
                continue
            if row["status"] == "downloading":
                abort(
                    409, "A selected video is downloading. Try again when it finishes."
                )
            deletable.append(video_id)

        for video_id in deletable:
            try:
                jellyfin.remove(conn, video_id)
                _media_path(video_id).unlink(missing_ok=True)
            except OSError as exc:
                if failure is None:
                    failure = exc
                continue
            conn.execute(
                "UPDATE videos SET status = 'deleted', bytes = 0, error = NULL WHERE id = ?",
                (video_id,),
            )
    if failure is not None:
        g.error_code = "storage_delete_failed"
        g.request_exception = failure
        abort(500, "Some selected video files could not be deleted.")
    return {}
