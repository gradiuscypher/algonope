import time
import unittest
from contextlib import closing

if __package__:
    from .test_app import OTHER_ID, VIDEO_ID, AppFixture
else:
    from test_app import OTHER_ID, VIDEO_ID, AppFixture

SEARCH = "/api/discover/search"
DOWNLOAD = "/api/discover/download"
PUBLISHED = 1_700_000_000


class DiscoveryTests(AppFixture, unittest.TestCase):
    def unassigned_channel(self, letter):
        channel_id = self.channel([self.admin_id], letter)
        self.request(self.admin, "PUT", f"/api/channels/{channel_id}", {"user_ids": []})
        return channel_id

    def seed_index(self, channel_id, *uploads, age=0, status="ready", error=None):
        with closing(self.db.connect()) as db, db:
            db.execute(
                "UPDATE catalog_jobs SET status = ?, updated = ?, error = ? WHERE channel_id = ?",
                (status, int(time.time()) - age, error, channel_id),
            )
            db.executemany(
                "INSERT INTO catalog (channel_id, video_id, title, published, position) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    (channel_id, video_id, title, published, position)
                    for position, (video_id, title, published) in enumerate(uploads)
                ),
            )

    def search(self, client, query="", channel_id=None, page=1, **options):
        return self.request(
            client,
            "POST",
            SEARCH,
            {"query": query, "channel_id": channel_id, "page": page, **options},
        )

    def queue(self, client, channel_id, video_id=VIDEO_ID):
        return self.request(
            client, "POST", DOWNLOAD, {"channel_id": channel_id, "video_id": video_id}
        )["status"]

    def test_each_account_discovers_only_assigned_channels_and_uploads(self):
        kid_id, kid = self.kid("child")
        parent_channel = self.channel([self.admin_id])
        kid_channel = self.channel([kid_id], "B")
        unassigned = self.unassigned_channel("C")
        self.seed_index(parent_channel, (VIDEO_ID, "Parent upload", PUBLISHED))
        self.seed_index(kid_channel, (OTHER_ID, "Child upload", 0))
        self.seed_index(unassigned, ("hidden00001", "Unassigned upload", PUBLISHED))

        for client, channel_id, name, video_id, title, published, foreign in (
            (
                self.admin,
                parent_channel,
                "Channel A",
                VIDEO_ID,
                "Parent upload",
                PUBLISHED,
                kid_channel,
            ),
            (
                kid,
                kid_channel,
                "Channel B",
                OTHER_ID,
                "Child upload",
                0,
                parent_channel,
            ),
        ):
            with self.subTest(channel=name):
                self.assertEqual(
                    self.request(client, "GET", "/api/discover"),
                    {"channels": [{"id": channel_id, "name": name}]},
                )
                result = self.search(client)
                self.assertEqual(result["total"], 1)
                self.assertEqual(
                    result["videos"],
                    [
                        {
                            "id": video_id,
                            "title": title,
                            "channel_id": channel_id,
                            "channel_name": name,
                            "published": published,
                            "status": "available",
                            "error": None,
                        }
                    ],
                )
                self.assert_denied(
                    client.post(
                        SEARCH, json={"query": "", "channel_id": foreign, "page": 1}
                    )
                )

    def test_search_matches_literal_case_insensitive_title_substrings(self):
        channel = self.channel([self.admin_id])
        other = self.channel([self.admin_id], "B")
        self.seed_index(
            channel,
            (VIDEO_ID, "A Straße 100%_OFF special", PUBLISHED),
            (OTHER_ID, "A STRASSE 100xOFF special", PUBLISHED),
            ("other000002", "A STRASSE 100%XOFF special", PUBLISHED),
            ("other000004", "A STRASSE 100x_OFF special", PUBLISHED),
        )
        self.seed_index(other, ("other000003", "Straße 100%_OFF", PUBLISHED))

        result = self.search(self.admin, "strasse 100%_off", channel)
        self.assertEqual(result["total"], 1)
        self.assertEqual([video["id"] for video in result["videos"]], [VIDEO_ID])
        all_channels = self.search(self.admin, "strasse 100%_off")
        self.assertCountEqual(
            [video["id"] for video in all_channels["videos"]], [VIDEO_ID, "other000003"]
        )
        self.assertEqual(self.search(self.admin, VIDEO_ID)["total"], 0)

    def test_empty_browse_paginates_all_uploads_without_overlap(self):
        first = self.channel([self.admin_id])
        second = self.channel([self.admin_id], "B")
        ids = [f"upload{number:05d}" for number in range(53)]
        self.seed_index(first, *((video_id, "Same title", 0) for video_id in ids[::2]))
        self.seed_index(
            second, *((video_id, "Same title", 0) for video_id in ids[1::2])
        )

        browsed = []
        for page, size in ((1, 24), (2, 24), (3, 5), (4, 0)):
            with self.subTest(page=page):
                result = self.search(self.admin, page=page)
                self.assertEqual(
                    (result["page"], result["page_size"], result["total"]),
                    (page, 24, 53),
                )
                self.assertEqual(len(result["videos"]), size)
                self.assertEqual(
                    self.search(self.admin, page=page)["videos"], result["videos"]
                )
                browsed.extend(video["id"] for video in result["videos"])
        self.assertCountEqual(browsed, ids)

    def test_download_denies_unindexed_ids_and_wrong_channels(self):
        channel = self.channel([self.admin_id])
        other = self.channel([self.admin_id], "B")
        foreign = self.unassigned_channel("C")
        self.seed_index(channel, (VIDEO_ID, "Indexed upload", PUBLISHED))
        self.seed_index(other)
        self.seed_index(foreign, (OTHER_ID, "Foreign upload", PUBLISHED))
        self.seed_video(channel, "rss00000001")

        for channel_id, video_id in (
            (channel, "unknown0001"),
            (channel, "rss00000001"),
            (other, VIDEO_ID),
            (foreign, OTHER_ID),
        ):
            with self.subTest(channel_id=channel_id, video_id=video_id):
                self.assert_denied(
                    self.admin.post(
                        DOWNLOAD, json={"channel_id": channel_id, "video_id": video_id}
                    )
                )
        self.assert_denied(
            self.admin.post(
                DOWNLOAD,
                json={"channel_id": channel, "url": "https://example.invalid/video"},
            ),
            400,
        )
        self.assert_denied(
            self.app.test_client().post(
                DOWNLOAD, json={"channel_id": channel, "video_id": VIDEO_ID}
            ),
            401,
        )
        (upload,) = self.search(self.admin, channel_id=channel)["videos"]
        self.assertEqual(upload["status"], "available")

    def test_revocation_denies_download_of_previously_discovered_upload(self):
        kid_id, kid = self.kid("child")
        channel = self.channel([self.admin_id, kid_id])
        self.seed_index(channel, (VIDEO_ID, "Shared upload", PUBLISHED))
        (upload,) = self.search(kid)["videos"]

        self.request(
            self.admin, "PUT", f"/api/channels/{channel}", {"user_ids": [self.admin_id]}
        )

        self.assertEqual(self.request(kid, "GET", "/api/discover"), {"channels": []})
        self.assertEqual(self.search(kid)["videos"], [])
        self.assert_denied(
            kid.post(
                DOWNLOAD,
                json={"channel_id": upload["channel_id"], "video_id": upload["id"]},
            )
        )
        self.assertEqual(self.search(self.admin)["videos"][0]["status"], "available")

    def test_download_queue_is_idempotent_for_pending_downloading_and_ready_uploads(
        self,
    ):
        kid_id, kid = self.kid("child")
        channel = self.channel([self.admin_id, kid_id])
        ready_id = "ready000001"
        self.seed_index(
            channel,
            (VIDEO_ID, "Indexed upload", PUBLISHED),
            (ready_id, "Already downloaded", PUBLISHED),
        )
        self.seed_video(channel, ready_id)

        self.assertEqual(self.queue(kid, channel), "pending")
        self.assertEqual(self.queue(self.admin, channel), "pending")
        with closing(self.db.connect()) as db, db:
            db.execute("UPDATE videos SET attempts = 1 WHERE id = ?", (VIDEO_ID,))
        self.assertEqual(self.queue(kid, channel), "retrying")
        self.assertEqual(
            {video["id"]: video["status"] for video in self.search(kid)["videos"]},
            {VIDEO_ID: "retrying", ready_id: "ready"},
        )
        with closing(self.db.connect()) as db, db:
            db.execute(
                "UPDATE videos SET status = 'downloading', attempts = 2 WHERE id = ?",
                (VIDEO_ID,),
            )
        self.assertEqual(self.queue(kid, channel), "downloading")
        self.assertEqual(self.queue(kid, channel, ready_id), "ready")
        self.assertEqual(
            {video["id"]: video["status"] for video in self.search(kid)["videos"]},
            {VIDEO_ID: "downloading", ready_id: "ready"},
        )

    def test_explicit_download_retries_a_failed_upload(self):
        channel = self.channel([self.admin_id])
        self.seed_index(channel, (VIDEO_ID, "An older upload", PUBLISHED))
        with closing(self.db.connect()) as db, db:
            db.execute(
                "INSERT INTO videos (id, channel_id, title, published, status, attempts, error) "
                "VALUES (?, ?, ?, ?, 'failed', 99, 'Download failed')",
                (VIDEO_ID, channel, "An older upload", PUBLISHED),
            )

        (failed,) = self.search(self.admin)["videos"]
        self.assertEqual(
            (failed["status"], failed["error"]), ("failed", "Download failed")
        )
        self.assertEqual(self.queue(self.admin, channel), "pending")
        (retried,) = self.search(self.admin)["videos"]
        self.assertEqual((retried["status"], retried["error"]), ("pending", None))
        with closing(self.db.connect()) as db:
            row = db.execute(
                "SELECT attempts FROM videos WHERE id = ?", (VIDEO_ID,)
            ).fetchone()
            self.assertEqual(row["attempts"], 0)

    def test_admin_tombstones_cannot_be_downloaded_from_discovery(self):
        kid_id, kid = self.kid("child")
        channel = self.channel([self.admin_id, kid_id])
        self.seed_index(channel, (VIDEO_ID, "Deleted upload", PUBLISHED))
        self.seed_video(channel)
        self.request(self.admin, "POST", "/api/storage/delete", {"ids": [VIDEO_ID]})

        for client in (kid, self.admin):
            self.assertEqual(self.search(client)["videos"][0]["status"], "deleted")
            self.assert_denied(
                client.post(
                    DOWNLOAD, json={"channel_id": channel, "video_id": VIDEO_ID}
                ),
                409,
            )
        self.assertEqual(self.search(kid)["videos"][0]["status"], "deleted")

    def test_search_recovers_missing_or_stale_indexes_in_scope(self):
        stale = self.channel([self.admin_id])
        missing = self.channel([self.admin_id], "B")
        foreign = self.unassigned_channel("C")
        self.seed_index(stale, (VIDEO_ID, "Cached upload", PUBLISHED), age=90_000)
        # Simulate channels saved before indexing on creation was introduced.
        with closing(self.db.connect()) as db, db:
            db.execute(
                "DELETE FROM catalog_jobs WHERE channel_id IN (?, ?)",
                (missing, foreign),
            )

        self.library(self.admin)
        self.request(self.admin, "GET", "/api/discover")
        self.assertEqual(self.queue(self.admin, stale), "pending")
        self.assert_denied(
            self.admin.post(
                SEARCH, json={"query": "", "channel_id": foreign, "page": 1}
            )
        )
        self.assert_denied(
            self.admin.post(
                SEARCH, json={"query": "x" * 101, "channel_id": None, "page": 1}
            ),
            400,
        )
        with closing(self.db.connect()) as db:
            # Polling the API here would itself schedule the indexes under test.
            self.assertEqual(
                [
                    tuple(row)
                    for row in db.execute("SELECT channel_id, status FROM catalog_jobs")
                ],
                [(stale, "ready")],
            )

        scoped = self.search(self.admin, "cached", stale)
        self.assertTrue(scoped["indexing"])
        self.assertEqual([video["id"] for video in scoped["videos"]], [VIDEO_ID])
        with closing(self.db.connect()) as db:
            self.assertEqual(
                [
                    tuple(row)
                    for row in db.execute("SELECT channel_id, status FROM catalog_jobs")
                ],
                [(stale, "queued")],
            )

        self.assertTrue(self.search(self.admin)["indexing"])
        with closing(self.db.connect()) as db:
            self.assertEqual(
                {
                    row["channel_id"]
                    for row in db.execute(
                        "SELECT channel_id FROM catalog_jobs WHERE status = 'queued'"
                    )
                },
                {stale, missing},
            )

    def test_polling_does_not_retry_fresh_failed_indexes_but_refresh_or_expiry_does(
        self,
    ):
        fresh = self.channel([self.admin_id])
        expired = self.channel([self.admin_id], "B")
        error = "Could not list channel uploads"
        self.seed_index(fresh, status="failed", error=error)
        self.seed_index(expired, status="failed", error=error, age=90_000)

        for _ in range(2):
            result = self.search(self.admin, channel_id=fresh)
            self.assertFalse(result["indexing"])
            self.assertEqual(
                result["errors"],
                [{"channel_id": fresh, "name": "Channel A", "error": error}],
            )

        refreshed = self.search(self.admin, channel_id=fresh, refresh=True)
        self.assertTrue(refreshed["indexing"])
        self.assertEqual(refreshed["errors"], [])
        expired_result = self.search(self.admin, channel_id=expired)
        self.assertTrue(expired_result["indexing"])
        self.assertEqual(expired_result["errors"], [])
