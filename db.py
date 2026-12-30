import os
import sqlite3
from contextlib import closing
from pathlib import Path

from flask import g

DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR") or DATA_DIR)
MEDIA = DOWNLOAD_DIR / "media"
_SCHEMA = Path(__file__).with_name("schema.sql")


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(DATA_DIR / "app.db")
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = connect()
    return g.db


def close_db(_error: BaseException | None = None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    MEDIA.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(connect()) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(_SCHEMA.read_text(encoding="utf-8"))
        # Web and worker can start together against a pre-cooldown database.
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE channel_preferences SET playback_rate = 2 WHERE playback_rate > 2"
            )
            if not db.execute(
                "SELECT 1 FROM pragma_table_info('settings') WHERE name = 'cooldown_seconds'"
            ).fetchone():
                db.execute(
                    "ALTER TABLE settings ADD COLUMN cooldown_seconds INTEGER "
                    "CHECK (cooldown_seconds BETWEEN 0 AND 86400)"
                )
                # The old worker called retryable attempts failed; three was terminal.
                db.execute(
                    "UPDATE videos SET status = 'pending' WHERE status = 'failed' AND attempts < 3"
                )


def retry_download(conn: sqlite3.Connection, video_id: str) -> bool:
    return bool(
        conn.execute(
            "UPDATE videos SET status = 'pending', attempts = 0, error = NULL, bytes = 0 "
            "WHERE id = ? AND status = 'failed'",
            (video_id,),
        ).rowcount
    )
