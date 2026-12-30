import importlib
import unittest
from contextlib import closing
from unittest.mock import patch

if __package__:
    from .test_app import PASSWORD, AppFixture
else:
    from test_app import PASSWORD, AppFixture


class SettingsTests(AppFixture, unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", WORKER_INTERVAL_SECONDS="900"))
        super().setUp()

    def test_only_admins_can_read_or_change_settings(self):
        _, kid = self.kid("child")
        for client, status in ((self.app.test_client(), 401), (kid, 403)):
            with self.subTest(status=status):
                self.assert_denied(client.get("/api/settings"), status)
                self.assert_denied(client.get("/api/queue"), status)
                self.assert_denied(
                    client.post("/api/storage/retry", json={"video_id": "test"}), status
                )
                self.assert_denied(
                    client.put("/api/settings", json={"max_downloads": 4}), status
                )
        self.assertEqual(
            self.request(self.admin, "GET", "/api/settings"),
            {"max_downloads": 1, "cooldown_seconds": 900},
        )

    def test_admin_can_read_default_and_update_to_valid_limits(self):
        path = "/api/settings"
        self.assertEqual(
            self.request(self.admin, "GET", path),
            {"max_downloads": 1, "cooldown_seconds": 900},
        )
        for value in (2, 4, 1):
            with self.subTest(value=value):
                expected = {"max_downloads": value, "cooldown_seconds": 0}
                self.assertEqual(
                    self.request(self.admin, "PUT", path, expected), expected
                )
                self.assertEqual(self.request(self.admin, "GET", path), expected)

    def test_invalid_limits_leave_settings_unchanged(self):
        path = "/api/settings"
        current = {"max_downloads": 3, "cooldown_seconds": 123}
        self.request(self.admin, "PUT", path, current)
        for value in (True, False, 2.0, 2.5, 0, 5, "2", None):
            with self.subTest(value=value):
                self.assert_denied(
                    self.admin.put(path, json={"max_downloads": value}), 400
                )
                self.assertEqual(self.request(self.admin, "GET", path), current)
        self.assert_denied(self.admin.put(path, json={}), 400)
        for invalid in (-1, 86401, True, 0.5, None, "0"):
            self.assert_denied(
                self.admin.put(
                    path, json={"max_downloads": 2, "cooldown_seconds": invalid}
                ),
                400,
            )
        self.assertEqual(self.request(self.admin, "GET", path), current)

    def test_download_limit_survives_app_startup(self):
        path = "/api/settings"
        expected = {"max_downloads": 4, "cooldown_seconds": 86400}
        self.request(self.admin, "PUT", path, expected)

        client = importlib.import_module("app").create_app().test_client()
        self.request(
            client, "POST", "/api/login", {"username": "parent", "password": PASSWORD}
        )
        self.assertEqual(self.request(client, "GET", path), expected)

    def test_upgrade_preserves_exhausted_jobs_and_only_migrates_old_failures_once(self):
        channel = self.channel([self.admin_id])
        with closing(self.db.connect()) as conn, conn:
            conn.execute("ALTER TABLE settings DROP COLUMN cooldown_seconds")
            conn.executemany(
                "INSERT INTO videos(id,channel_id,title,published,status,attempts) "
                "VALUES (?,?,'Video',1,'failed',?)",
                [("eligible", channel, 2), ("exhausted", channel, 3)],
            )
        self.db.init_db()
        with closing(self.db.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO videos(id,channel_id,title,published,status,attempts) "
                "VALUES ('no-retries',?,'Video',1,'failed',1)",
                (channel,),
            )
        self.db.init_db()
        storage = self.request(self.admin, "GET", "/api/storage")
        self.assertEqual(
            {v["id"]: v["status"] for v in storage["videos"]},
            {"eligible": "retrying", "exhausted": "failed", "no-retries": "failed"},
        )

    def test_countdown_uses_earliest_free_slot_and_current_settings(self):
        channel = self.channel([self.admin_id])
        with closing(self.db.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO videos (id,channel_id,title,published) VALUES ('waiting',?,'Waiting',1)",
                (channel,),
            )
            conn.executemany(
                "INSERT INTO download_slots VALUES(?,?,?)",
                [(0, 990, 0), (1, 980, 0), (2, 999, 1)],
            )

        def queue():
            with patch("settings.time", return_value=1000):
                return self.request(self.admin, "GET", "/api/queue")

        self.assertEqual(queue()["next_in_seconds"], 890)
        with closing(self.db.connect()) as conn, conn:
            conn.execute("INSERT INTO download_active VALUES (1,'other')")
        self.assertIsNone(queue()["next_in_seconds"])
        self.request(
            self.admin,
            "PUT",
            "/api/settings",
            {"max_downloads": 2, "cooldown_seconds": 40},
        )
        self.assertEqual(queue()["next_in_seconds"], 30)
        self.request(self.admin, "PUT", "/api/settings", {"max_downloads": 3})
        self.assertEqual(queue()["next_in_seconds"], 14)
        self.request(
            self.admin,
            "PUT",
            "/api/settings",
            {"max_downloads": 3, "cooldown_seconds": 0},
        )
        self.assertEqual(queue()["next_in_seconds"], 0)
        with closing(self.db.connect()) as conn, conn:
            conn.execute("INSERT INTO download_blocked VALUES(1)")
        blocked = queue()
        self.assertTrue(blocked["low_disk"])
        self.assertIsNone(blocked["next_in_seconds"])
        self.request(self.admin, "PUT", f"/api/channels/{channel}", {"user_ids": []})
        self.assertEqual(queue()["pending"], 0)

    def test_interrupted_download_does_not_occupy_a_slot(self):
        channel = self.channel([self.admin_id])
        other = self.channel([self.admin_id], "B")
        with closing(self.db.connect()) as conn, conn:
            conn.executemany(
                "INSERT INTO videos (id,channel_id,title,published,status,attempts) "
                "VALUES (?,?,'Video',1,?,?)",
                [
                    ("interrupted", channel, "downloading", 1),
                    ("waiting", channel, "pending", 0),
                ],
            )

        def queue():
            status = self.request(self.admin, "GET", "/api/queue")
            return status["downloading"], status["next_in_seconds"]

        self.assertEqual(queue(), (0, 0))

        with closing(self.db.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO videos (id,channel_id,title,published,status,attempts) "
                "VALUES ('active',?,'Video',1,'downloading',1)",
                (other,),
            )
            conn.execute("INSERT INTO download_active VALUES (0,'active')")
        self.assertEqual(queue(), (1, None))

        self.request(self.admin, "PUT", f"/api/channels/{other}", {"user_ids": []})
        self.assertEqual(queue(), (0, None))

    def test_only_terminal_failures_can_be_manually_retried(self):
        channel = self.channel([self.admin_id])
        with closing(self.db.connect()) as conn, conn:
            conn.executemany(
                "INSERT INTO videos (id,channel_id,title,published,status,attempts,error) VALUES (?,?,'Video',1,?,?, 'Last error')",
                [("again", channel, "pending", 1), ("stopped", channel, "failed", 4)],
            )
        self.request(self.admin, "POST", f"/api/channels/{channel}/sync", {})
        queue = self.request(self.admin, "GET", "/api/queue")
        self.assertEqual(
            (queue["pending"], queue["retrying"], queue["failed"]), (1, 1, 1)
        )
        path = "/api/storage/retry"
        self.assert_denied(self.admin.post(path, json={"video_id": "again"}), 409)
        self.request(self.admin, "POST", path, {"video_id": "stopped"})
        self.assert_denied(self.admin.post(path, json={"video_id": "stopped"}), 409)
        storage = self.request(self.admin, "GET", "/api/storage")
        self.assertEqual(
            {v["id"]: (v["status"], v["error"]) for v in storage["videos"]},
            {"again": ("retrying", "Last error"), "stopped": ("pending", None)},
        )
