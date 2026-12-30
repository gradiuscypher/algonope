import importlib
import os
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __package__:
    from .test_app import MEDIA_BYTES, OTHER_ID, VIDEO_ID, AppFixture
else:
    from test_app import MEDIA_BYTES, OTHER_ID, VIDEO_ID, AppFixture


FIRST = (VIDEO_ID, "First upload", 1_700_000_000)
SECOND = (OTHER_ID, "Second upload", 1_700_000_001)
FIRST_CORRECTED = (VIDEO_ID, "First upload", 1_700_000_002)


def write_download(video_id: str, path: Path) -> None:
    path.write_bytes(MEDIA_BYTES)


class WorkerFixture(AppFixture):
    max_retries = None

    def setUp(self):
        self.enterContext(
            patch.dict(
                os.environ,
                MIN_FREE_BYTES=str(2 * 1024**3),
                FEED_INTERVAL_SECONDS="3600",
            )
        )
        if self.max_retries is None:
            os.environ.pop("MAX_RETRIES", None)
        else:
            os.environ["MAX_RETRIES"] = self.max_retries
        super().setUp()
        self.worker = importlib.import_module("worker")
        self.enterContext(patch("youtube_catalog.uploads", return_value=()))
        self.channel_id = self.channel([self.admin_id])
        self.feed.side_effect = None
        self.feed.return_value = [FIRST]
        self.download.side_effect = write_download

    def tick(self):
        with patch.object(
            self.worker.shutil,
            "disk_usage",
            return_value=SimpleNamespace(free=8 * 1024**3),
        ):
            self.worker.tick()

    def sync(self):
        self.request(self.admin, "POST", f"/api/channels/{self.channel_id}/sync", {})
        self.tick()

    def library_ids(self):
        return [video["id"] for video in self.library(self.admin)["videos"]]

    def storage_statuses(self):
        return {
            video["id"]: video["status"]
            for video in self.request(self.admin, "GET", "/api/storage")["videos"]
        }


class WorkerTests(WorkerFixture, unittest.TestCase):
    def test_repeated_feed_does_not_download_an_existing_video_again(self):
        self.tick()
        self.assertEqual(self.library_ids(), [VIDEO_ID])
        media = self.db.MEDIA / f"{VIDEO_ID}.mp4"
        self.assertEqual(media.read_bytes(), MEDIA_BYTES)
        self.download.reset_mock()
        self.feed.return_value = [FIRST_CORRECTED]

        self.sync()

        self.download.assert_not_called()
        self.assertEqual(self.library_ids(), [VIDEO_ID])
        self.assertEqual(
            self.request(self.admin, "GET", "/api/storage")["used"], len(MEDIA_BYTES)
        )

    def test_deleted_upload_stays_deleted_when_it_appears_with_a_new_upload(self):
        self.tick()
        self.assertEqual(self.library_ids(), [VIDEO_ID])
        self.request(self.admin, "POST", "/api/storage/delete", {"ids": [VIDEO_ID]})
        self.download.reset_mock()
        self.feed.return_value = [FIRST_CORRECTED, SECOND]

        self.sync()

        self.assertEqual(self.library_ids(), [OTHER_ID])
        self.assertFalse((self.db.MEDIA / f"{VIDEO_ID}.mp4").exists())
        self.assertEqual((self.db.MEDIA / f"{OTHER_ID}.mp4").read_bytes(), MEDIA_BYTES)
        self.download.assert_called_once()
        self.assertEqual(self.download.call_args.args[0], OTHER_ID)
        storage = self.request(self.admin, "GET", "/api/storage")
        self.assertEqual([video["id"] for video in storage["videos"]], [OTHER_ID])

    def test_new_feed_entry_with_same_timestamp_is_not_skipped(self):
        self.tick()
        self.feed.return_value = [FIRST, (OTHER_ID, "Same second", FIRST[2])]

        self.sync()

        self.assertEqual(
            self.storage_statuses(), {VIDEO_ID: "ready", OTHER_ID: "ready"}
        )

    def test_feed_corrects_the_air_date_of_an_already_downloaded_manual_upload(self):
        with closing(self.db.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO videos (id, channel_id, title, published) VALUES (?, ?, ?, 0)",
                (VIDEO_ID, self.channel_id, FIRST[1]),
            )
            conn.execute("INSERT INTO manual_uploads VALUES (?)", (VIDEO_ID,))
        self.feed.return_value = []
        self.tick()
        export = self.db.DOWNLOAD_DIR / "jellyfin"
        (old_episode,) = export.rglob("*.mp4")
        self.assertIn("0000-00-00", old_episode.name)

        self.feed.return_value = [FIRST]
        self.sync()

        (episode,) = export.rglob("*.mp4")
        self.assertIn("2023-11-14", episode.name)
        self.assertFalse(old_episode.exists())
        self.assertEqual(episode.read_bytes(), MEDIA_BYTES)
        self.download.assert_called_once()

    def test_channel_without_assignments_does_not_fetch_or_download(self):
        channel_url = f"/api/channels/{self.channel_id}"
        self.request(self.admin, "PUT", channel_url, {"user_ids": []})

        self.sync()

        self.feed.assert_not_called()
        self.download.assert_not_called()
        self.assertEqual(self.request(self.admin, "GET", "/api/storage")["videos"], [])

        self.request(self.admin, "PUT", channel_url, {"user_ids": [self.admin_id]})
        self.sync()
        self.assertEqual(self.library_ids(), [VIDEO_ID])

    def test_fresh_upload_downloads_before_a_newer_retry_then_retry_succeeds(self):
        self.feed.return_value = [FIRST_CORRECTED, SECOND]
        self.download.side_effect = self.youtube.YouTubeError("Extractor failed")

        self.tick()
        self.assertEqual(
            self.storage_statuses(), {VIDEO_ID: "retrying", OTHER_ID: "pending"}
        )

        self.download.side_effect = write_download
        self.tick()
        self.assertEqual(
            self.storage_statuses(), {VIDEO_ID: "retrying", OTHER_ID: "ready"}
        )
        self.tick()
        self.assertEqual(
            self.storage_statuses(), {VIDEO_ID: "ready", OTHER_ID: "ready"}
        )
        self.assertEqual(
            [call.args[0] for call in self.download.call_args_list],
            [VIDEO_ID, OTHER_ID, VIDEO_ID],
        )
        self.assertEqual((self.db.MEDIA / f"{VIDEO_ID}.mp4").read_bytes(), MEDIA_BYTES)

    def test_default_retry_budget_exhausts_until_admin_explicitly_retries(self):
        self.download.side_effect = self.youtube.YouTubeError("Extractor failed")

        for attempts, status in enumerate(
            ("retrying", "retrying", "retrying", "failed"), start=1
        ):
            with self.subTest(attempts=attempts):
                self.tick()
                self.assertEqual(self.storage_statuses(), {VIDEO_ID: status})
                self.assertEqual(self.download.call_count, attempts)

        self.feed.return_value = [FIRST_CORRECTED]
        self.sync()
        self.tick()
        self.assertEqual(self.storage_statuses(), {VIDEO_ID: "failed"})
        self.assertEqual(self.download.call_count, 4)

        self.assertEqual(
            self.request(
                self.admin, "POST", "/api/storage/retry", {"video_id": VIDEO_ID}
            ),
            {"status": "pending"},
        )
        self.assertEqual(self.storage_statuses(), {VIDEO_ID: "pending"})
        self.tick()
        self.assertEqual(self.storage_statuses(), {VIDEO_ID: "retrying"})
        self.assertEqual(self.download.call_count, 5)


class ZeroRetriesTests(WorkerFixture, unittest.TestCase):
    max_retries = "0"

    def test_busy_and_disk_deferrals_are_free_but_first_failure_is_terminal(self):
        self.download.side_effect = self.youtube.DiskFull("No space left on device")
        self.tick()
        self.assertEqual(self.storage_statuses(), {VIDEO_ID: "pending"})
        self.download.side_effect = self.youtube.Busy("Extractor busy")
        self.tick()
        self.assertEqual(self.storage_statuses(), {VIDEO_ID: "pending"})

        self.download.side_effect = self.youtube.YouTubeError("Extractor failed")
        self.tick()
        self.assertEqual(self.storage_statuses(), {VIDEO_ID: "failed"})
        self.tick()
        self.assertEqual(self.download.call_count, 3)
