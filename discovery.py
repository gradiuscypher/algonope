"""Search and queue downloads from the viewer's assigned channels."""

from time import time

from flask import Blueprint, abort, g, request

from auth import login_required
from db import get_db, retry_download

bp = Blueprint("discovery", __name__, url_prefix="/api/discover")

_PAGE_SIZE = 24
_INDEX_MAX_AGE = 24 * 60 * 60
_CATALOG = "FROM access AS a JOIN catalog AS item ON item.channel_id = a.channel_id"


def _body(required, *, optional=()):
    data = request.get_json()
    if not required <= data.keys() or data.keys() - required - set(optional):
        abort(400, "Invalid discovery request.")
    return data


def _channel_id(value):
    if type(value) is not int or not 0 < value < 2**63:
        abort(400, "Choose a valid channel.")
    return value


def _text(value, message):
    if not isinstance(value, str):
        abort(400, message)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        abort(400, message)
    return value


def _require_current_session(conn):
    if (
        conn.execute(
            "SELECT 1 FROM users WHERE id = ? AND version = ?",
            (g.user["id"], g.user["version"]),
        ).fetchone()
        is None
    ):
        abort(401, "Sign in first.")


@bp.get("")
@login_required
def list_channels():
    conn = get_db()
    with conn:
        conn.execute("BEGIN")
        _require_current_session(conn)
        rows = conn.execute(
            """
            SELECT c.id, c.name FROM access AS a
            JOIN channels AS c ON c.id = a.channel_id
            WHERE a.user_id = ? ORDER BY c.name COLLATE NOCASE, c.id
            """,
            (g.user["id"],),
        )
        return {"channels": [dict(row) for row in rows]}


def _queue_indexes(conn, scope, params):
    with conn:
        conn.execute(
            f"""
            INSERT INTO catalog_jobs (channel_id, status, updated)
            SELECT a.channel_id, 'queued', 0 FROM access AS a
            JOIN users AS u ON u.id = a.user_id AND u.version = :version
            WHERE {scope}
            ON CONFLICT(channel_id) DO UPDATE SET status = 'queued', error = NULL
            WHERE catalog_jobs.status IN ('ready', 'failed')
              AND (catalog_jobs.updated < :cutoff
                   OR (:refresh AND catalog_jobs.status = 'failed'))
            """,
            params,
        )


@bp.post("/search")
@login_required
def search():
    body = _body({"query", "channel_id", "page"}, optional=("refresh",))
    query = _text(body["query"], "Enter a query of up to 100 characters.")
    if len(query) > 100:
        abort(400, "Enter a query of up to 100 characters.")
    channel_id = None if body["channel_id"] is None else _channel_id(body["channel_id"])
    page, refresh = body["page"], body.get("refresh", False)
    if type(page) is not int or page < 1 or type(refresh) is not bool:
        abort(400, "Choose a valid page and refresh option.")

    conn = get_db()
    scope = "a.user_id = :user_id"
    if channel_id is not None:
        scope += " AND a.channel_id = :channel_id"
    matches = (
        f"WHERE {scope} AND (:needle = '' OR instr(casefold(item.title), :needle) > 0)"
    )
    params = {
        "user_id": g.user["id"],
        "version": g.user["version"],
        "channel_id": channel_id,
        "refresh": refresh,
        "cutoff": int(time()) - _INDEX_MAX_AGE,
        "needle": query.casefold(),
    }
    _queue_indexes(conn, scope, params)
    conn.create_function("casefold", 1, str.casefold, deterministic=True)
    # Keep the count, page and job states in one snapshot without holding a write lock.
    with conn:
        conn.execute("BEGIN")
        _require_current_session(conn)
        if (
            channel_id is not None
            and conn.execute(
                f"SELECT 1 FROM access AS a WHERE {scope}", params
            ).fetchone()
            is None
        ):
            abort(404, "Channel not found.")
        total = conn.execute(
            f"SELECT COUNT(*) {_CATALOG} {matches}", params
        ).fetchone()[0]
        offset = (page - 1) * _PAGE_SIZE
        videos = []
        if offset < total:
            rows = conn.execute(
                f"""
                SELECT item.video_id AS id, item.title, item.channel_id,
                    c.name AS channel_name,
                    COALESCE(NULLIF(v.published, 0), item.published) AS published,
                    COALESCE(v.display_status, 'available') AS status, v.error
                {_CATALOG}
                JOIN channels AS c ON c.id = item.channel_id
                LEFT JOIN download_states AS v
                    ON v.channel_id = item.channel_id AND v.id = item.video_id
                {matches}
                ORDER BY item.position, item.channel_id, item.video_id
                LIMIT :limit OFFSET :offset
                """,
                {**params, "limit": _PAGE_SIZE, "offset": offset},
            )
            videos = [dict(row) for row in rows]
        indexing = False
        errors = []
        for row in conn.execute(
            f"""
            SELECT j.channel_id, c.name, j.status, j.error FROM access AS a
            JOIN channels AS c ON c.id = a.channel_id
            JOIN catalog_jobs AS j ON j.channel_id = a.channel_id
            WHERE {scope} AND j.status != 'ready'
            ORDER BY c.name COLLATE NOCASE, c.id
            """,
            params,
        ):
            if row["status"] == "failed":
                errors.append(
                    {
                        "channel_id": row["channel_id"],
                        "name": row["name"],
                        "error": row["error"],
                    }
                )
            else:
                indexing = True
    return {
        "videos": videos,
        "page": page,
        "total": total,
        "page_size": _PAGE_SIZE,
        "indexing": indexing,
        "errors": errors,
    }


@bp.post("/download")
@login_required
def download():
    body = _body({"channel_id", "video_id"})
    channel_id = _channel_id(body["channel_id"])
    video_id = _text(body["video_id"], "Choose a valid video.")
    if not video_id:
        abort(400, "Choose a valid video.")
    conn = get_db()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_current_session(conn)
        item = conn.execute(
            f"""
            SELECT item.title, item.published, v.display_status AS status
            {_CATALOG}
            LEFT JOIN download_states AS v ON v.channel_id = item.channel_id AND v.id = item.video_id
            WHERE a.user_id = ? AND a.channel_id = ? AND item.video_id = ?
            """,
            (g.user["id"], channel_id, video_id),
        ).fetchone()
        if item is None:
            abort(404, "Video not found.")
        status = item["status"]
        if status == "deleted":
            abort(409, "This video was deleted and cannot be downloaded.")
        if status == "failed":
            retry_download(conn, video_id)
            return {"status": "pending"}
        if status is not None:
            return {"status": status}
        inserted = conn.execute(
            """
            INSERT INTO videos (id, channel_id, title, published) VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO NOTHING
            """,
            (video_id, channel_id, item["title"], item["published"]),
        )
        if not inserted.rowcount:
            abort(404, "Video not found.")
        conn.execute("INSERT INTO manual_uploads (video_id) VALUES (?)", (video_id,))
    return {"status": "pending"}
