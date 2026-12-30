import importlib
import os
import unittest
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

if __package__:
    from .test_app import AppFixture
else:
    from test_app import AppFixture


GIB = 1024**3
TIMEOUT = 5


class ConcurrencyTests(AppFixture, unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.dict(
                os.environ,
                MIN_FREE_BYTES=str(2 * GIB),
                FEED_INTERVAL_SECONDS="3600",
                MAX_RETRIES="3",
            )
        )
        super().setUp()
        self.worker = importlib.import_module("worker")
        self.enterContext(patch("youtube_catalog.uploads", return_value=()))
        self.channel_id = self.channel([self.admin_id])
        self.feed.side_effect = None
        self.feed.return_value = []
        self.download.side_effect = self.write_download
        self.clock = 0
        self.free = 12 * GIB
        self.started = Queue()
        self.release = {}
        self.enterContext(
            patch.object(
                self.worker.shutil,
                "disk_usage",
                side_effect=lambda _path: SimpleNamespace(
                    total=16 * GIB, free=self.free
                ),
            )
        )

    def seed_uploads(self, count):
        ids = [f"upload{index:05d}" for index in range(count)]
        self.release.update((video_id, Event()) for video_id in ids)
        with closing(self.db.connect()) as conn, conn:
            conn.executemany(
                "INSERT INTO videos (id, channel_id, title, published) VALUES (?, ?, ?, ?)",
                (
                    (
                        video_id,
                        self.channel_id,
                        f"Upload {index}",
                        1_700_000_000 + index,
                    )
                    for index, video_id in enumerate(ids)
                ),
            )
        return ids

    @contextmanager
    def scheduler(self):
        with (
            closing(self.db.connect()) as conn,
            self.worker._Scheduler(conn, clock=lambda: self.clock) as scheduler,
        ):
            try:
                yield scheduler
            finally:
                for event in self.release.values():
                    event.set()

    def write_download(self, video_id, path):
        with self.youtube.extraction_slot():
            path.write_bytes(video_id.encode())
            self.started.put((video_id, path))
            self.assertTrue(
                self.release[video_id].wait(TIMEOUT), "download not released"
            )

    def finish_one(self, scheduler, video_id):
        self.release[video_id].set()
        done, _ = wait(
            scheduler.jobs.values(), timeout=TIMEOUT, return_when=FIRST_COMPLETED
        )
        self.assertEqual(len(done), 1, "only the released download should finish")
        next(iter(done)).result()
        scheduler.step()

    def set_limits(self, limit, cooldown=900):
        settings = {"max_downloads": limit, "cooldown_seconds": cooldown}
        self.assertEqual(
            self.request(self.admin, "PUT", "/api/settings", settings), settings
        )

    def video_ids(self, status):
        return {
            video["id"]
            for video in self.request(self.admin, "GET", "/api/storage")["videos"]
            if video["status"] == status
        }

    def test_four_downloads_claim_distinct_uploads_and_keep_staging_isolated(self):
        all_ids = set(self.seed_uploads(6))
        self.set_limits(4)
        with self.scheduler() as scheduler:
            scheduler.step()
            started = dict(self.started.get(timeout=TIMEOUT) for _ in range(4))
            self.assertEqual(
                len(started), 4, "each download must claim a different upload"
            )
            self.assertEqual(len({path.parent for path in started.values()}), 4)
            self.assertEqual(self.video_ids("downloading"), started.keys())
            self.assertEqual(self.video_ids("pending"), all_ids - started.keys())

            first_id = next(iter(started))
            self.finish_one(scheduler, first_id)
            self.assertEqual(self.video_ids("ready"), {first_id})
            self.assertEqual(self.video_ids("pending"), all_ids - started.keys())
            for video_id, path in started.items():
                if video_id != first_id:
                    self.assertEqual(path.read_bytes(), video_id.encode())
                    self.release[video_id].set()
            for future in scheduler.jobs.values():
                future.result(timeout=TIMEOUT)

        self.assertEqual(self.video_ids("ready"), started.keys())
        for video_id in started:
            final = self.db.MEDIA / f"{video_id}.mp4"
            self.assertEqual(final.read_bytes(), video_id.encode())

    def test_interrupted_downloads_recover_after_shared_child_lock_closes(self):
        retryable, exhausted = self.seed_uploads(2)
        self.set_limits(1, cooldown=0)
        with closing(self.db.connect()) as conn, conn:
            conn.executemany(
                "UPDATE videos SET status = 'downloading', attempts = ? WHERE id = ?",
                ((3, retryable), (4, exhausted)),
            )
        stages = (
            self.db.MEDIA / ".incoming",
            self.db.MEDIA / ".incoming-jobs" / "stale-job",
        )
        for stage in stages:
            stage.mkdir(parents=True)
            (stage / f"{retryable}.mp4.part").write_bytes(b"still in use")

        with self.youtube.extraction_slot() as lock:
            child_fd = os.dup(lock.fileno())
        try:
            # The parent closed its fd, but the extractor still holds the shared lock.
            self.worker.tick()
            self.assertEqual(self.video_ids("downloading"), {retryable, exhausted})
            for stage in stages:
                self.assertEqual(
                    (stage / f"{retryable}.mp4.part").read_bytes(), b"still in use"
                )
        finally:
            os.close(child_fd)

        def fail_download(video_id, path):
            self.write_download(video_id, path)
            raise self.youtube.YouTubeError("Extractor failed")

        self.download.side_effect = fail_download
        with self.scheduler() as scheduler:
            scheduler.step(stopping=lambda: True)
            self.assertEqual(self.video_ids("retrying"), {retryable})
            self.assertEqual(self.video_ids("failed"), {exhausted})
            for stage in stages:
                self.assertFalse(stage.exists())

            scheduler.step()
            video_id, _ = self.started.get(timeout=TIMEOUT)
            self.assertEqual(video_id, retryable)
            self.finish_one(scheduler, retryable)
            self.assertEqual(self.video_ids("failed"), {retryable, exhausted})

    def test_interrupted_slot_pauses_new_downloads_then_resumes_with_cooldown(self):
        waiting, interrupted = self.seed_uploads(2)
        self.set_limits(1, cooldown=60)
        with closing(self.db.connect()) as conn:
            video, _ = self.worker._claim(conn, 0, 0)
        self.assertEqual(video["id"], interrupted)

        # Retain a shared extraction lock as an orphaned child would.
        with self.youtube.extraction_slot() as lock:
            child_fd = os.dup(lock.fileno())
        try:
            with self.scheduler() as scheduler:
                scheduler.step()
                self.assertEqual(self.video_ids("downloading"), {interrupted})
                self.assertEqual(self.video_ids("pending"), {waiting})
        finally:
            os.close(child_fd)

        with self.scheduler() as scheduler:
            scheduler.step()
            self.assertEqual(self.video_ids("retrying"), {interrupted})
            self.assertEqual(self.video_ids("pending"), {waiting})
            self.clock = 59
            scheduler.step()
            self.assertEqual(self.video_ids("pending"), {waiting})
            self.clock = 60
            scheduler.step()
            video_id, _ = self.started.get(timeout=TIMEOUT)
            self.assertEqual(video_id, waiting)
            self.finish_one(scheduler, waiting)

    def test_metadata_lookup_can_run_during_download_but_rejects_another_lookup(self):
        (video_id,) = self.seed_uploads(1)
        lookup_started = Event()
        release_lookup = Event()
        metadata = b'{"channel_id":"UCAAAAAAAAAAAAAAAAAAAAAA","title":"Channel"}'

        def communicate(*, timeout):
            lookup_started.set()
            self.assertTrue(
                release_lookup.wait(TIMEOUT), "metadata lookup not released"
            )
            return metadata, b""

        def lookup():
            return self.youtube._run(["--dump-single-json"], 45, metadata=True)

        with self.scheduler() as scheduler:
            scheduler.step()
            self.started.get(timeout=TIMEOUT)
            with (
                patch.object(
                    self.youtube.subprocess,
                    "Popen",
                    return_value=SimpleNamespace(communicate=communicate, returncode=0),
                ),
                ThreadPoolExecutor(max_workers=1) as pool,
            ):
                future = pool.submit(lookup)
                try:
                    self.assertTrue(
                        lookup_started.wait(TIMEOUT), "lookup did not start"
                    )
                    self.assertEqual(self.video_ids("downloading"), {video_id})
                    with self.assertRaises(self.youtube.Busy):
                        lookup()
                finally:
                    release_lookup.set()
                self.assertEqual(future.result(timeout=TIMEOUT), metadata)
            self.finish_one(scheduler, video_id)
        self.assertEqual(self.video_ids("ready"), {video_id})

    def test_changed_limit_adds_capacity_and_drains_without_cancelling_downloads(self):
        self.seed_uploads(5)
        self.set_limits(1)
        with self.scheduler() as scheduler:
            scheduler.step()
            first, _ = self.started.get(timeout=TIMEOUT)
            self.assertEqual(self.video_ids("downloading"), {first})

            self.set_limits(3)
            scheduler.step()
            second, _ = self.started.get(timeout=TIMEOUT)
            third, _ = self.started.get(timeout=TIMEOUT)
            self.assertEqual(self.video_ids("downloading"), {first, second, third})

            self.set_limits(1)
            scheduler.step()
            self.assertEqual(self.video_ids("downloading"), {first, second, third})
            for completed, still_active in (
                (first, {second, third}),
                (second, {third}),
            ):
                self.finish_one(scheduler, completed)
                self.clock += 901
                scheduler.step()
                self.assertEqual(self.video_ids("downloading"), still_active)
                self.assertIn(completed, self.video_ids("ready"))

            self.finish_one(scheduler, third)
            self.clock += 901
            scheduler.step()
            replacement, _ = self.started.get(timeout=TIMEOUT)
            self.assertEqual(self.video_ids("ready"), {first, second, third})
            self.assertEqual(self.video_ids("downloading"), {replacement})
            self.assertEqual(len(self.video_ids("pending")), 1)

    def test_live_cooldown_edits_use_the_existing_slots_finish_time(self):
        all_ids = set(self.seed_uploads(2))
        self.set_limits(1, cooldown=60)
        with self.scheduler() as scheduler:
            scheduler.step()
            first, _ = self.started.get(timeout=TIMEOUT)
            self.finish_one(scheduler, first)
            self.assertEqual(self.video_ids("ready"), {first})

            self.clock += 30
            self.set_limits(1, cooldown=120)
            self.clock += 30
            scheduler.step()
            self.assertEqual(self.video_ids("pending"), all_ids - {first})

            self.set_limits(1, cooldown=55)
            scheduler.step()
            second, _ = self.started.get(timeout=TIMEOUT)
            self.assertEqual(self.video_ids("downloading"), all_ids - {first})
            self.finish_one(scheduler, second)
            self.assertEqual(self.video_ids("ready"), all_ids)

    def test_local_quota_deferral_stays_visible_until_the_slot_retries(self):
        (video_id,) = self.seed_uploads(1)
        self.set_limits(1, cooldown=900)
        self.download.side_effect = self.youtube.DiskFull("Disk quota exceeded")

        with self.scheduler() as scheduler:
            scheduler.step()
            (attempt,) = scheduler.jobs.values()
            attempt.result(timeout=TIMEOUT)
            scheduler.step()

            queue = self.request(self.admin, "GET", "/api/queue")
            self.assertTrue(queue["low_disk"])
            self.assertEqual(self.video_ids("pending"), {video_id})

            self.download.side_effect = self.write_download
            self.clock = 14
            scheduler.step()
            self.assertEqual(self.video_ids("pending"), {video_id})
            self.clock = 15
            scheduler.step()
            started, _ = self.started.get(timeout=TIMEOUT)
            self.assertEqual(started, video_id)
            self.finish_one(scheduler, video_id)
            self.assertEqual(self.video_ids("ready"), {video_id})

    def test_disk_reserve_and_each_concurrent_download_require_headroom(self):
        all_ids = set(self.seed_uploads(3))
        self.set_limits(3)
        with self.scheduler() as scheduler:
            self.free = 4 * GIB - 1
            scheduler.step()
            self.assertEqual(self.video_ids("pending"), all_ids)

            self.free = 6 * GIB - 1
            scheduler.step()
            first, _ = self.started.get(timeout=TIMEOUT)
            self.assertEqual(self.video_ids("pending"), all_ids - {first})

            self.free += 1
            scheduler.step()
            second, _ = self.started.get(timeout=TIMEOUT)
            self.assertEqual(self.video_ids("downloading"), {first, second})
            self.assertEqual(self.video_ids("pending"), all_ids - {first, second})
