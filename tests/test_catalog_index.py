import importlib
import os
import unittest
from contextlib import closing
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from yt_dlp.utils import DownloadError

if __package__:
    from .test_app import MEDIA_BYTES, OTHER_ID, VIDEO_ID
    from .test_youtube_catalog import (
        FOREIGN_CHANNEL_ID,
        LEAP_DAY,
        UPSTREAM_DETAIL,
        CatalogFixture,
        entry,
    )
else:
    from test_app import MEDIA_BYTES, OTHER_ID, VIDEO_ID
    from test_youtube_catalog import (
        FOREIGN_CHANNEL_ID,
        LEAP_DAY,
        UPSTREAM_DETAIL,
        CatalogFixture,
        entry,
    )


GIB = 1024**3
TIMEOUT = 5


def write_media(_video_id, path):
    path.write_bytes(MEDIA_BYTES)
    return LEAP_DAY


class _DiscoveryFixture(CatalogFixture):
    def setUp(self):
        super().setUp()
        self.index = importlib.import_module("catalog_index")
        self.viewer_id, self.viewer = self.kid("viewer")
        self.channel_id = self.channel([self.viewer_id])

    def search(self, *, query="", refresh=False, channel=None):
        return self.request(
            self.viewer,
            "POST",
            "/api/discover/search",
            {
                "query": query,
                "page": 1,
                "channel_id": self.channel_id if channel is None else channel,
                "refresh": refresh,
            },
        )

    def queue_download(self, video_id):
        return self.request(
            self.viewer,
            "POST",
            "/api/discover/download",
            {"channel_id": self.channel_id, "video_id": video_id},
        )["status"]


class CatalogIndexTests(_DiscoveryFixture, unittest.TestCase):
    def test_first_index_publishes_partial_results_and_keeps_late_batches(self):
        def entries():
            for number in range(601):
                if number == 600:
                    partial = self.search()
                    self.assertTrue(partial["indexing"])
                    self.assertGreater(partial["total"], 0)
                    self.assertLessEqual(partial["total"], 600)
                title = "Sentinel upload" if number in {0, 300, 600} else "Upload"
                yield entry(f"upload{number:05d}", title)

        self.listing(entries())
        self.assertTrue(self.index.run_next())
        completed = self.search()
        self.assertFalse(completed["indexing"])
        self.assertEqual(completed["total"], 601)
        self.assertEqual(
            {video["id"] for video in self.search(query="sentinel")["videos"]},
            {"upload00000", "upload00300", "upload00600"},
        )
        self.assertFalse(self.index.run_next())

    def test_failed_refresh_keeps_the_last_complete_index_until_explicit_retry(self):
        self.listing([entry(VIDEO_ID, "Previously indexed")])
        self.search()
        self.assertTrue(self.index.run_next())
        with closing(self.db.connect()) as conn, conn:
            conn.execute(
                "UPDATE catalog_jobs SET updated = updated - ? WHERE channel_id = ?",
                (2 * 24 * 60 * 60, self.channel_id),
            )

        def broken_entries():
            for number in range(120):
                yield entry(f"broken{number:05d}", "Do not publish from failed refresh")
            raise DownloadError(UPSTREAM_DETAIL)

        self.listing(broken_entries())
        self.assertTrue(self.search()["indexing"])
        self.assertTrue(self.index.run_next())
        failed = self.search()
        self.assertFalse(failed["indexing"])
        self.assertEqual([video["id"] for video in failed["videos"]], [VIDEO_ID])
        (error,) = failed["errors"]
        self.assertEqual(error["channel_id"], self.channel_id)
        self.assertTrue(error["error"])
        self.assertNotIn(UPSTREAM_DETAIL, error["error"])
        self.assertFalse(self.index.run_next())

        self.listing([entry(OTHER_ID, "Updated index")])
        self.assertTrue(self.search(refresh=True)["indexing"])
        self.assertTrue(self.index.run_next())
        recovered = self.search()
        self.assertFalse(recovered["indexing"])
        self.assertEqual(recovered["errors"], [])
        self.assertEqual([video["id"] for video in recovered["videos"]], [OTHER_ID])

    def test_recovery_requeues_a_job_interrupted_by_a_worker_restart(self):
        def interrupted_entries():
            for number in range(self.index._BATCH_SIZE):
                yield entry(f"upload{number:05d}", "Previously seen upload")
            raise KeyboardInterrupt

        self.listing(interrupted_entries())
        with self.assertRaises(KeyboardInterrupt):
            self.index.run_next()
        partial = self.search()
        self.assertTrue(partial["indexing"])
        self.assertEqual(partial["total"], self.index._BATCH_SIZE)
        self.assertFalse(self.index.run_next())

        with closing(self.db.connect()) as conn, conn:
            self.index.recover(conn)
        self.listing([entry(VIDEO_ID, "Recovered upload")])
        self.assertTrue(self.index.run_next())
        result = self.search()
        self.assertFalse(result["indexing"])
        self.assertEqual([video["id"] for video in result["videos"]], [VIDEO_ID])

    def test_revocation_between_batches_releases_index_until_reassignment(self):
        def uploads():
            yield from (
                entry(f"upload{number:05d}", "Existing upload")
                for number in range(self.index._BATCH_SIZE)
            )
            self.fail("an unassigned channel read the next page")

        self.listing(uploads())
        record = self.index._record

        def record_then_revoke(*args):
            saved = record(*args)
            self.request(
                self.admin, "PUT", f"/api/channels/{self.channel_id}", {"user_ids": []}
            )
            return saved

        with patch.object(self.index, "_record", side_effect=record_then_revoke):
            self.assertTrue(self.index.run_next())
        self.assertFalse(self.index.run_next())

        self.request(
            self.admin,
            "PUT",
            f"/api/channels/{self.channel_id}",
            {"user_ids": [self.viewer_id]},
        )
        self.assertTrue(self.search()["indexing"])
        self.listing([entry(VIDEO_ID, "Updated upload")])
        self.assertTrue(self.index.run_next())
        self.assertEqual([video["id"] for video in self.search()["videos"]], [VIDEO_ID])


class CatalogIngestionTests(_DiscoveryFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        with patch.dict(
            os.environ,
            MIN_FREE_BYTES=str(2 * GIB),
            FEED_INTERVAL_SECONDS="3600",
            WORKER_INTERVAL_SECONDS="900",
        ):
            self.worker = importlib.import_module("worker")
        self.enterContext(
            patch.object(
                self.worker.shutil,
                "disk_usage",
                return_value=SimpleNamespace(total=16 * GIB, free=12 * GIB),
            )
        )
        self.feed.side_effect = None
        self.feed.return_value = []
        self.download.side_effect = write_media

    def test_an_older_manual_upload_does_not_trigger_first_feed_backfill(self):
        self.listing([entry(VIDEO_ID, "Older manual upload", upload_date="20240229")])
        self.search()
        self.assertTrue(self.index.run_next())
        self.assertEqual(self.queue_download(VIDEO_ID), "pending")
        self.feed.assert_not_called()
        rss = [
            (f"fresh{index:06d}", f"RSS upload {index}", 1_720_000_000 - index)
            for index in range(5)
        ]
        self.feed.return_value = rss

        self.worker.tick()

        storage = self.request(self.admin, "GET", "/api/storage")
        self.assertEqual(
            {video["id"] for video in storage["videos"]},
            {VIDEO_ID, "fresh000000", "fresh000001", "fresh000002"},
        )

    def test_assigned_download_becomes_ready_while_another_channel_is_indexing(self):
        self.listing([entry(VIDEO_ID, "Undated catalog upload")])
        self.search()
        self.assertTrue(self.index.run_next())
        self.assertEqual(self.search()["videos"][0]["published"], 0)
        self.assertEqual(self.queue_download(VIDEO_ID), "pending")
        self.assertEqual(self.library(self.viewer)["videos"], [])

        second_channel = self.channel([self.viewer_id], "B")
        started, release = Event(), Event()

        def blocked_entries():
            started.set()
            self.assertTrue(release.wait(TIMEOUT), "metadata extraction not released")
            yield entry(OTHER_ID, "Other channel upload")

        self.listing(blocked_entries(), FOREIGN_CHANNEL_ID)
        with (
            closing(self.db.connect()) as conn,
            self.worker._Scheduler(conn) as scheduler,
        ):
            try:
                scheduler.step()
                self.assertTrue(started.wait(TIMEOUT), "index job never started")
                (download,) = scheduler.jobs.values()
                download.result(timeout=TIMEOUT)
                self.assertTrue(self.search(channel=second_channel)["indexing"])
                self.assertEqual(self.queue_download(VIDEO_ID), "ready")
                (video,) = self.library(self.viewer)["videos"]
                self.assertEqual(
                    (video["id"], video["published"]), (VIDEO_ID, LEAP_DAY)
                )
                (upload,) = self.search()["videos"]
                self.assertEqual(
                    (upload["status"], upload["published"]), ("ready", LEAP_DAY)
                )
                with self.viewer.get(f"/api/videos/{VIDEO_ID}/stream") as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.data, MEDIA_BYTES)
            finally:
                release.set()
