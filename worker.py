"""Run with `python worker.py` to poll assigned channels and download MP4s."""

import errno
import fcntl
import logging
import os
import select
import shutil
import signal
import sqlite3
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event

import catalog_index
import db
import jellyfin
import settings
import youtube


def _setting(name, default, minimum=1):
    value = int(os.environ.get(name, default))
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}.")
    return value


FEED_INTERVAL_SECONDS = _setting("FEED_INTERVAL_SECONDS", 3600)
MIN_FREE_BYTES = _setting("MIN_FREE_BYTES", 2 * 1024**3, minimum=0)
MAX_RETRIES = _setting("MAX_RETRIES", 3, minimum=0)
_IDLE_INTERVAL_SECONDS = 15
_FEEDS_PER_TICK = 4
# The two capped streams and their combined MP4 can coexist during the merge.
_DOWNLOAD_HEADROOM = 4 * youtube.MAX_STREAM_BYTES
_ASSIGNED = "EXISTS (SELECT 1 FROM access WHERE channel_id = channels.id)"
_LOG = logging.getLogger("algonope.worker")


def _log_failure(level, event, stage, exc, **fields):
    diagnostic = (
        getattr(exc, "diagnostic", None)
        if isinstance(exc, youtube.YouTubeError)
        else None
    )
    details = [f"error_type={type(exc).__name__}"]
    if diagnostic:
        # Built by the extractor from fixed labels and numeric fields, not output.
        details.extend((f"worker_step={stage}", diagnostic))
    else:
        details.append(f"stage={stage}")
    if isinstance(exc, OSError) and exc.errno is not None:
        details.append(f"errno={exc.errno}")
    if isinstance(exc, sqlite3.Error) and (
        code := getattr(exc, "sqlite_errorname", None)
    ):
        details.append(f"sqlite_error={code}")
    details.extend(f"{key}={value}" for key, value in fields.items())
    _LOG.log(level, "%s %s", event, " ".join(details))


def _stage_root():
    return db.MEDIA / ".incoming-jobs"


def _remove_stage(stage, step):
    try:
        shutil.rmtree(stage)
    except FileNotFoundError:
        pass
    except OSError as exc:
        _log_failure(logging.WARNING, "staging_cleanup_failed", step, exc)


def _failure_status(attempts):
    return "pending" if attempts <= MAX_RETRIES else "failed"


def _start_queue(conn):
    with conn:
        conn.execute("DELETE FROM download_blocked")
        # A smaller budget can exhaust previously scheduled retries, never the reverse.
        conn.execute(
            "UPDATE videos SET status = 'failed', "
            "error = COALESCE(error, 'Download retry limit reached.') "
            "WHERE status = 'pending' AND attempts > ?",
            (min(MAX_RETRIES, 2**63 - 1),),
        )


def _recover(conn):
    """Reconcile interrupted attempts and close their slots, or defer while a child lives."""
    stages = (db.MEDIA / ".incoming", _stage_root())
    slots = [row["slot"] for row in conn.execute("SELECT slot FROM download_active")]
    stale = conn.execute(
        "SELECT COUNT(*) FROM videos WHERE status = 'downloading'"
    ).fetchone()[0]
    if not (slots or stale or any(stage.exists() for stage in stages)):
        return (), 0
    recovered = []
    try:
        # A child can still be running if the previous worker was forcibly killed.
        with youtube.extraction_slot(recovery=True):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                for row in conn.execute(
                    "SELECT id, attempts FROM videos WHERE status = 'downloading'"
                ).fetchall():
                    video_id = row["id"]
                    final = db.MEDIA / f"{video_id}.mp4"
                    if final.is_file() and (size := final.stat().st_size) > 0:
                        conn.execute(
                            "UPDATE videos SET status = 'ready', bytes = ?, error = NULL WHERE id = ?",
                            (size, video_id),
                        )
                        recovered.append(video_id)
                    else:
                        status = _failure_status(row["attempts"])
                        conn.execute(
                            "UPDATE videos SET status = ?, error = ? WHERE id = ?",
                            (
                                status,
                                "Download interrupted; the worker restarted.",
                                video_id,
                            ),
                        )
                        _LOG.warning(
                            "download_interrupted stage=recovery attempt=%d max_attempts=%d retry=%s",
                            row["attempts"],
                            MAX_RETRIES + 1,
                            "eligible" if status == "pending" else "exhausted",
                        )
                finished_at = time.time()
                for slot in slots:
                    _finish_download(conn, slot, finished_at, False)
            for stage in stages:
                _remove_stage(stage, "recovery")
    except youtube.Busy as exc:
        _log_failure(
            logging.INFO,
            "recovery_deferred",
            "recovery_lock",
            exc,
            stale_jobs=stale,
        )
        return None
    for video_id in recovered:
        _LOG.info("publish_recovered")
        jellyfin.publish(video_id)
    return slots, finished_at


def _due_feeds(conn):
    now = int(time.time())
    return conn.execute(
        f"SELECT id, youtube_id, last_sync, error FROM channels WHERE {_ASSIGNED} "
        "AND (last_sync = 0 OR last_sync <= ?) ORDER BY last_sync, id LIMIT ?",
        (now - FEED_INTERVAL_SECONDS, _FEEDS_PER_TICK),
    ).fetchall()


def _poll(conn, due):
    for channel in due:
        channel_id = channel["id"]
        stamp = int(time.time())
        with conn:
            claimed = conn.execute(
                f"UPDATE channels SET last_sync = ? WHERE id = ? AND last_sync = ? AND {_ASSIGNED}",
                (stamp, channel_id, channel["last_sync"]),
            ).rowcount
        if not claimed:
            continue
        try:
            entries = youtube.feed(channel["youtube_id"])
        except youtube.YouTubeError as exc:
            error = str(exc)
            with conn:
                recorded = conn.execute(
                    f"UPDATE channels SET error = ? WHERE id = ? AND last_sync = ? AND {_ASSIGNED}",
                    (error, channel_id, stamp),
                ).rowcount
            if recorded and channel["error"] != error:
                _log_failure(
                    logging.WARNING,
                    "feed_failed",
                    "fetch_feed",
                    exc,
                    channel_id=channel_id,
                    retry_after_seconds=FEED_INTERVAL_SECONDS,
                )
            continue
        republish = []
        with conn:
            recorded = conn.execute(
                f"UPDATE channels SET error = NULL WHERE id = ? AND last_sync = ? AND {_ASSIGNED}",
                (channel_id, stamp),
            ).rowcount
            if not recorded:
                continue
            newest = conn.execute(
                "SELECT MAX(published) FROM videos WHERE channel_id = ? "
                "AND NOT EXISTS (SELECT 1 FROM manual_uploads WHERE video_id = videos.id)",
                (channel_id,),
            ).fetchone()[0]
            # RSS is authoritative for uploads first queued manually. Graduate all
            # matching entries after reading the watermark, even outside the slice.
            for video_id, _, published in entries:
                if conn.execute(
                    "DELETE FROM manual_uploads WHERE video_id = ? AND EXISTS ("
                    "SELECT 1 FROM videos WHERE id = manual_uploads.video_id AND channel_id = ?)",
                    (video_id, channel_id),
                ).rowcount:
                    corrected = conn.execute(
                        "UPDATE videos SET published = ? WHERE id = ? AND published <> ? RETURNING status",
                        (published, video_id, published),
                    ).fetchone()
                    if corrected and corrected["status"] == "ready":
                        republish.append(video_id)
            if newest is None:
                entries = sorted(entries, key=lambda entry: entry[2], reverse=True)[:3]
            else:
                # Distinct uploads can share the watermark's second. IDs deduplicate.
                entries = (entry for entry in entries if entry[2] >= newest)
            conn.executemany(
                "INSERT INTO videos(id, channel_id, title, published) VALUES (?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
                (
                    (video_id, channel_id, title, published)
                    for video_id, title, published in entries
                ),
            )
        for video_id in republish:
            jellyfin.publish(video_id)
        if channel["error"]:
            _LOG.info("feed_recovered channel_id=%d", channel_id)


def _required_space(active):
    return MIN_FREE_BYTES + (active + 1) * _DOWNLOAD_HEADROOM


def _claim(conn, slot, reserved):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        video = conn.execute(
            "SELECT id, attempts FROM videos WHERE status = 'pending' "
            "AND EXISTS (SELECT 1 FROM access WHERE access.channel_id = videos.channel_id) "
            "ORDER BY attempts, published DESC, id LIMIT 1"
        ).fetchone()
        if video is None:
            conn.execute("DELETE FROM download_blocked")
            return None, False
        required = _required_space(reserved)
        free = shutil.disk_usage(db.MEDIA).free
        if free < required:
            if _mark_low_disk(conn):
                _LOG.warning(
                    "download_deferred stage=claim cause=low_disk free_bytes=%d required_bytes=%d",
                    free,
                    required,
                )
            return None, True
        # Clear the previous disk deferral only when a slot can actually retry.
        conn.execute("DELETE FROM download_blocked")
        conn.execute(
            "UPDATE videos SET status = 'downloading', attempts = attempts + 1 WHERE id = ?",
            (video["id"],),
        )
        conn.execute(
            "INSERT INTO download_active(slot, video_id) VALUES (?, ?)",
            (slot, video["id"]),
        )
        return video, False


def _mark_low_disk(conn):
    return conn.execute(
        "INSERT INTO download_blocked(id) VALUES (1) ON CONFLICT(id) DO NOTHING"
    ).rowcount


def _restore(conn, video):
    conn.execute(
        "UPDATE videos SET status = 'pending', attempts = ? WHERE id = ? AND status = 'downloading'",
        (video["attempts"], video["id"]),
    )


def _finish_download(conn, slot, finished_at, busy):
    conn.execute(
        "INSERT INTO download_slots(slot, finished_at, busy) VALUES (?, ?, ?) "
        "ON CONFLICT(slot) DO UPDATE SET finished_at = excluded.finished_at, busy = excluded.busy",
        (slot, finished_at, busy),
    )
    conn.execute("DELETE FROM download_active WHERE slot = ?", (slot,))


def _download(conn, video):
    video_id = video["id"]
    stage = None
    ready = False
    step = "create_staging"
    try:
        root = _stage_root()
        root.mkdir(mode=0o700, exist_ok=True)
        stage = Path(tempfile.mkdtemp(dir=root))
        staged = stage / f"{video_id}.mp4"
        step = "download_mp4"
        published = youtube.download(video_id, staged) or 0
        step = "verify_mp4"
        size = staged.stat().st_size
        if size == 0:
            raise youtube.YouTubeError(
                "No MP4 was downloaded.",
                diagnostic="stage=verify_mp4 cause=empty_output",
            )
        step = "check_disk_reserve"
        if (free := shutil.disk_usage(db.MEDIA).free) < MIN_FREE_BYTES:
            with conn:
                _restore(conn, video)
                if _mark_low_disk(conn):
                    _LOG.warning(
                        "download_deferred stage=%s cause=low_disk free_bytes=%d required_bytes=%d",
                        step,
                        free,
                        MIN_FREE_BYTES,
                    )
            return False
        step = "set_permissions"
        staged.chmod(0o644)
        step = "record_ready"
        with conn:
            ready = (
                conn.execute(
                    "UPDATE videos SET status = 'ready', bytes = ?, error = NULL, "
                    "published = CASE WHEN published = 0 THEN ? ELSE published END "
                    "WHERE id = ? AND status = 'downloading' "
                    "AND EXISTS (SELECT 1 FROM access WHERE access.channel_id = videos.channel_id)",
                    (size, published, video_id),
                ).rowcount
                > 0
            )
            if ready:
                # The uncommitted write excludes storage deletion until the rename completes.
                step = "move_to_library"
                staged.replace(db.MEDIA / staged.name)
                step = "commit_ready"
            else:
                _restore(conn, video)
    except youtube.Busy as exc:
        _log_failure(
            logging.INFO,
            "download_deferred",
            step,
            exc,
            attempt_consumed="false",
            retry_after_seconds=settings.BUSY_DELAY,
        )
        with conn:
            _restore(conn, video)
        return False
    except (youtube.YouTubeError, OSError) as exc:
        if isinstance(exc, youtube.DiskFull) or (
            isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT)
        ):
            with conn:
                _restore(conn, video)
                if _mark_low_disk(conn):
                    _log_failure(logging.WARNING, "download_deferred", step, exc)
            return False
        error = (
            str(exc)
            if isinstance(exc, youtube.YouTubeError)
            else "Could not write the video to media storage."
        )
        attempt = video["attempts"] + 1
        status = _failure_status(attempt)
        _log_failure(
            logging.WARNING,
            "download_failed",
            step,
            exc,
            attempt=attempt,
            max_attempts=MAX_RETRIES + 1,
            retry="eligible" if status == "pending" else "exhausted",
        )
        with conn:
            conn.execute(
                "UPDATE videos SET status = ?, error = ? WHERE id = ? AND status = 'downloading'",
                (status, error, video_id),
            )
        ready = False
    except sqlite3.Error as exc:
        _log_failure(logging.ERROR, "download_state_failed", step, exc)
        return (
            None  # Recovery must reconcile the claimed row once all jobs have drained.
        )
    finally:
        if stage is not None:
            _remove_stage(stage, "download_cleanup")
    if ready:
        _LOG.info("download_ready bytes=%d", size)
        jellyfin.publish(video_id)
    return True


def _run_feed(due):
    step = "connect_db"
    try:
        with closing(db.connect()) as conn:
            step = "poll_feeds"
            _poll(conn, due)
    except (sqlite3.Error, OSError) as exc:
        _log_failure(logging.ERROR, "feed_pass_failed", step, exc)


def _run_download(video, clock):
    step = "connect_db"
    try:
        with closing(db.connect()) as conn:
            step = "record_download_state"
            result = _download(conn, video)
    except (sqlite3.Error, OSError) as exc:
        _log_failure(logging.ERROR, "download_state_failed", step, exc)
        result = None
    return clock(), time.time(), result is False, result is None


def _run_index(stopping):
    try:
        return catalog_index.run_next(stopping=stopping)
    except (sqlite3.Error, OSError) as exc:
        _log_failure(logging.ERROR, "catalog_pass_failed", "index_catalog", exc)
        return None  # A claimed row may need to be requeued.


class _Scheduler:
    """The caller owns the worker lock and all claims; jobs own their DB connections."""

    def __init__(self, conn, *, clock=None, notify=None):
        self._conn = conn
        self._clock = clock if clock is not None else time.monotonic
        self._notify = notify
        _start_queue(conn)
        # Use wall time only to translate timestamps across worker lifetimes.
        now, wall_now = self._clock(), time.time()
        self._finished = {
            row["slot"]: (now + (row["finished_at"] - wall_now), row["busy"])
            for row in conn.execute(
                "SELECT slot, finished_at, busy FROM download_slots"
            )
        }
        self._pool = ThreadPoolExecutor(
            max_workers=settings.MAX_DOWNLOADS + 1, thread_name_prefix="algonope-worker"
        )
        self._index_pool = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="algonope-catalog"
        )
        self._stop_index = Event()
        self._index = None
        self._next_index_check = 0
        self._index_repair_needed = True
        self.jobs = {}
        self._feed = None
        self._next_feed_check = 0
        self._repair_needed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._stop_index.set()
        self._index_pool.shutdown()
        self._pool.shutdown()
        self._reap_downloads()

    def _reap_downloads(self):
        for slot, job in tuple(self.jobs.items()):
            if job.done():
                finished, wall_finished, busy, repair_needed = job.result()
                with self._conn:
                    _finish_download(self._conn, slot, wall_finished, busy)
                self._finished[slot] = finished, busy
                self._repair_needed |= repair_needed
                del self.jobs[slot]

    def _submit(self, pool, function, *args):
        future = pool.submit(function, *args)
        if self._notify is not None:
            future.add_done_callback(self._notify)
        return future

    def _schedule_index(self, now, stopping):
        if self._index is not None and self._index.done():
            result = self._index.result()
            self._index = None
            if result is None:
                self._index_repair_needed = True
            elif result:
                self._next_index_check = now
        if (
            self._index is not None
            or now < self._next_index_check
            or (stopping and stopping())
        ):
            return
        self._next_index_check = now + _IDLE_INTERVAL_SECONDS
        if self._index_repair_needed:
            catalog_index.recover(self._conn)
            self._index_repair_needed = False
        if catalog_index.has_queued(self._conn):
            self._index = self._submit(
                self._index_pool, _run_index, self._stop_index.is_set
            )

    def step(self, *, stopping=None):
        """Reap jobs and fill eligible slots; return seconds until the next idle check."""
        self._reap_downloads()
        if not self.jobs:
            recovered = _recover(self._conn)
            self._repair_needed = recovered is None
            if recovered is not None:
                slots, finished_at = recovered
                if slots:
                    finished = self._clock() + (finished_at - time.time())
                    for slot in slots:
                        self._finished[slot] = finished, False

        now = self._clock()
        if self._feed is not None and self._feed.done():
            self._feed.result()
            self._feed = None
        if self._feed is None and now >= self._next_feed_check:
            self._next_feed_check = now + _IDLE_INTERVAL_SECONDS
            if not (stopping and stopping()) and (due := _due_feeds(self._conn)):
                self._feed = self._submit(self._pool, _run_feed, due)
        self._schedule_index(now, stopping)

        limit, cooldown = settings.download_limits(self._conn)
        delay = _IDLE_INTERVAL_SECONDS
        if self._repair_needed:
            return delay
        for slot in range(limit):
            if len(self.jobs) >= limit or (stopping and stopping()):
                break
            if slot in self.jobs:
                continue
            if slot in self._finished:
                finished, busy = self._finished[slot]
                remaining = finished + (settings.BUSY_DELAY if busy else cooldown) - now
                if remaining > 0:
                    delay = min(delay, remaining)
                    continue
            video, _ = _claim(self._conn, slot, len(self.jobs))
            if video is None:
                break
            self.jobs[slot] = self._submit(
                self._pool, _run_download, video, self._clock
            )
        return delay


@contextmanager
def _worker_lock():
    with (db.DATA_DIR / ".worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def tick():
    """Synchronously poll due feeds and attempt one catalog job and one download."""
    step = "worker_lock"
    try:
        with _worker_lock() as acquired:
            if not acquired:
                return False
            step = "connect_db"
            with closing(db.connect()) as conn:
                step = "recovery"
                _start_queue(conn)
                recovered = _recover(conn)
                step = "poll_feeds"
                _poll(conn, _due_feeds(conn))
                step = "index_catalog"
                catalog_index.recover(conn)
                indexed = catalog_index.has_queued(conn) and catalog_index.run_next()
                if recovered is None:
                    return indexed
                step = "claim"
                video, disk_blocked = _claim(conn, 0, 0)
                if video is None:
                    return indexed or disk_blocked
                step = "download"
                result = _download(conn, video)
                with conn:
                    _finish_download(conn, 0, time.time(), result is False)
                return indexed or result is not False
    except (sqlite3.Error, OSError) as exc:
        _log_failure(logging.ERROR, "worker_pass_failed", step, exc)
        raise


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    try:
        db.init_db()
    except (sqlite3.Error, OSError) as exc:
        _log_failure(logging.ERROR, "worker_start_failed", "init_db", exc, exit_code=1)
        raise SystemExit(1) from None
    _LOG.info(
        "worker_started max_retries=%d feed_interval_seconds=%d",
        MAX_RETRIES,
        FEED_INTERVAL_SECONDS,
    )
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    def is_stopping():
        return stopping

    # Wake the coordinator for both job completions and signals without interrupting
    # a claim or raising asynchronously while the executor is draining.
    reader, writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    previous_wakeup = signal.set_wakeup_fd(writer)
    previous_term = signal.signal(signal.SIGTERM, stop)
    previous_int = signal.signal(signal.SIGINT, stop)

    def notify(_job):
        try:
            os.write(writer, b"x")
        except BlockingIOError:
            pass  # The pipe is already readable.

    def wait(delay):
        if not stopping and select.select([reader], [], [], delay)[0]:
            os.read(reader, 4096)

    try:
        while not stopping:
            try:
                with _worker_lock() as acquired:
                    if acquired:
                        with (
                            closing(db.connect()) as conn,
                            _Scheduler(conn, notify=notify) as scheduler,
                        ):
                            while not stopping:
                                try:
                                    delay = scheduler.step(stopping=is_stopping)
                                except (sqlite3.Error, OSError) as exc:
                                    _log_failure(
                                        logging.ERROR,
                                        "worker_pass_failed",
                                        "schedule",
                                        exc,
                                    )
                                    delay = _IDLE_INTERVAL_SECONDS
                                wait(delay)
            except (sqlite3.Error, OSError) as exc:
                _log_failure(logging.ERROR, "worker_pass_failed", "open_scheduler", exc)
            wait(_IDLE_INTERVAL_SECONDS)
    finally:
        signal.set_wakeup_fd(previous_wakeup)
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)
        os.close(writer)
        os.close(reader)
        _LOG.info("worker_stopped")


if __name__ == "__main__":
    main()
