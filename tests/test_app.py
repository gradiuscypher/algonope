import importlib
import os
import sys
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

PASSWORD = "sample-passphrase"
VIDEO_ID = "shared00001"
OTHER_ID = "other000001"
MEDIA_BYTES = b"0123456789abcdef"
APP_MODULES = (
    "app",
    "artwork",
    "auth",
    "catalog_index",
    "channels",
    "db",
    "discovery",
    "jellyfin",
    "library",
    "settings",
    "worker",
    "youtube",
    "youtube_catalog",
)


def restore_modules(originals):
    for name in APP_MODULES:
        sys.modules.pop(name, None)
    sys.modules.update(originals)


class AppFixture:
    def setUp(self):
        super().setUp()
        data_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ, DATA_DIR=data_dir, DOWNLOAD_DIR="", SECURE_COOKIE="0"
            )
        )
        originals = {
            name: sys.modules.pop(name) for name in APP_MODULES if name in sys.modules
        }
        self.addCleanup(restore_modules, originals)

        self.youtube = importlib.import_module("youtube")
        for name in ("resolve", "feed", "download"):
            mock = self.enterContext(
                patch.object(
                    self.youtube,
                    name,
                    side_effect=AssertionError(f"unexpected YouTube {name}"),
                )
            )
            setattr(self, name, mock)
        artwork = importlib.import_module("artwork")
        self.fetch = self.enterContext(patch.object(artwork, "fetch", return_value={}))
        self.db = importlib.import_module("db")
        self.app = importlib.import_module("app").create_app()
        self.app.testing = True
        self.admin = self.app.test_client()
        self.admin_id = self.request(
            self.admin,
            "POST",
            "/api/setup",
            {"username": "parent", "password": PASSWORD},
        )["user"]["id"]

    def request(self, client, method, path, body=None):
        response = client.open(path, method=method, json=body)
        self.assertTrue(
            200 <= response.status_code < 300, (method, path, response.get_data())
        )
        self.assertTrue(response.is_json, (method, path))
        return response.get_json()

    def kid(self, name):
        user = self.request(
            self.admin,
            "POST",
            "/api/users",
            {
                "username": name,
                "password": PASSWORD,
                "role": "kid",
            },
        )["user"]
        return user["id"], self.login(name)

    def login(self, name, password=PASSWORD):
        client = self.app.test_client()
        self.request(
            client, "POST", "/api/login", {"username": name, "password": password}
        )
        return client

    def channel(self, user_ids, letter="A"):
        self.resolve.side_effect = None
        self.resolve.return_value = ("UC" + letter * 22, f"Channel {letter}")
        return self.request(
            self.admin,
            "POST",
            "/api/channels",
            {
                "source": f"@channel{letter}",
                "user_ids": user_ids,
            },
        )["channel"]["id"]

    def library(self, client):
        return self.request(client, "GET", "/api/library")

    def seed_video(self, channel_id, video_id=VIDEO_ID, content=MEDIA_BYTES):
        with closing(self.db.connect()) as db, db:
            db.execute(
                "INSERT INTO videos (id, channel_id, title, published, status, bytes) "
                "VALUES (?, ?, ?, ?, 'ready', ?)",
                (
                    video_id,
                    channel_id,
                    f"Video {video_id}",
                    1_700_000_000,
                    len(content),
                ),
            )
        (self.db.MEDIA / f"{video_id}.mp4").write_bytes(content)

    def assert_denied(self, response, status=404):
        with response:
            self.assertEqual(response.status_code, status, response.get_data())
            self.assertIsInstance(response.get_json()["error"], str)


class AppTests(AppFixture, unittest.TestCase):
    def test_kids_only_see_and_play_their_assigned_videos(self):
        first_id, first = self.kid("first")
        second_id, second = self.kid("second")
        first_channel = self.channel([first_id])
        second_channel = self.channel([second_id], "B")
        self.seed_video(first_channel)
        self.seed_video(second_channel, OTHER_ID)

        for client, channel_id, own, foreign in (
            (first, first_channel, VIDEO_ID, OTHER_ID),
            (second, second_channel, OTHER_ID, VIDEO_ID),
        ):
            with self.subTest(video=own):
                library = self.library(client)
                self.assertEqual(
                    [channel["id"] for channel in library["channels"]], [channel_id]
                )
                self.assertEqual([video["id"] for video in library["videos"]], [own])
                self.assert_denied(client.get(f"/api/videos/{foreign}/stream"))
                self.assert_denied(client.post(f"/api/videos/{foreign}/cast", json={}))
                self.assert_denied(
                    client.post(
                        f"/api/videos/{foreign}/progress",
                        json={
                            "position": 5,
                            "duration": 20,
                            "watched": False,
                        },
                    )
                )

    def test_admin_library_shows_own_feed_not_every_managed_channel(self):
        kid_id, _ = self.kid("kid")
        own = self.channel([self.admin_id])
        other = self.channel([kid_id], "B")
        self.seed_video(own)
        self.seed_video(other, OTHER_ID)

        library = self.library(self.admin)
        self.assertEqual([channel["id"] for channel in library["channels"]], [own])
        self.assertEqual([video["id"] for video in library["videos"]], [VIDEO_ID])
        self.assert_denied(self.admin.get(f"/api/videos/{OTHER_ID}/stream"))

    def test_failed_login_does_not_authenticate(self):
        client = self.app.test_client()
        for name, password in (("parent", "wrong-password"), ("missing", PASSWORD)):
            with self.subTest(username=name):
                self.assert_denied(
                    client.post(
                        "/api/login",
                        json={
                            "username": name,
                            "password": password,
                        },
                    ),
                    401,
                )
                self.assertEqual(
                    self.request(client, "GET", "/api/session"),
                    {"setup": False, "user": None},
                )
                self.assert_denied(client.get("/api/library"), 401)

    def test_unrepresentable_account_ids_return_not_found(self):
        path = f"/api/users/{2**63}"
        self.assert_denied(self.admin.patch(path, json={"username": "renamed"}))
        self.assert_denied(self.admin.delete(path, json={}))

    def test_add_channel_rejects_deleted_viewer_before_resolving_source(self):
        kid_id, _ = self.kid("former-viewer")
        self.request(self.admin, "DELETE", f"/api/users/{kid_id}", {})
        self.resolve.side_effect = self.youtube.Busy("Extractor is already busy.")
        response = self.admin.post(
            "/api/channels", json={"source": "@channel", "user_ids": [kid_id]}
        )
        self.assert_denied(response, 400)
        self.assertEqual(
            response.get_json()["error"], "One or more user accounts do not exist."
        )

    def test_password_change_invalidates_existing_sessions_and_cast_url(self):
        kid_id, first = self.kid("kid")
        second = self.login("kid")
        self.seed_video(self.channel([kid_id]))
        url = self.request(first, "POST", f"/api/videos/{VIDEO_ID}/cast", {})["url"]
        self.request(
            self.admin, "PATCH", f"/api/users/{kid_id}", {"password": "new-passphrase"}
        )

        for client in (first, second):
            response = client.get("/api/library")
            self.assert_denied(response, 401)
            self.assertNotIn("Set-Cookie", response.headers)
            self.assertIsNone(self.request(client, "GET", "/api/session")["user"])
        self.assert_denied(self.app.test_client(use_cookies=False).get(url))
        self.assert_denied(
            first.post("/api/login", json={"username": "kid", "password": PASSWORD}),
            401,
        )
        session = self.request(
            self.login("kid", "new-passphrase"), "GET", "/api/session"
        )
        self.assertEqual(session["user"]["id"], kid_id)

    def test_progress_resumes_in_new_session_without_leaking_between_viewers(self):
        first_id, first = self.kid("first")
        second_id, second = self.kid("second")
        self.seed_video(self.channel([first_id, second_id]))
        progress_path = f"/api/videos/{VIDEO_ID}/progress"

        self.request(
            first,
            "POST",
            progress_path,
            {"position": 23.5, "duration": 95, "watched": False},
        )
        resumed = self.login("first")
        (video,) = self.library(resumed)["videos"]
        self.assertEqual(
            (video["position"], video["duration"], video["watched"]), (23.5, 95, 0)
        )
        self.assertGreater(video["updated"], 0)
        self.request(
            resumed,
            "POST",
            progress_path,
            {"position": 95, "duration": 95, "watched": True},
        )
        (video,) = self.library(first)["videos"]
        self.assertEqual(video["watched"], 1)
        (video,) = self.library(second)["videos"]
        self.assertEqual(
            (video["position"], video["duration"], video["watched"], video["updated"]),
            (0, 0, 0, 0),
        )

    def test_stream_serves_byte_ranges_and_rejects_unsatisfiable_range(self):
        self.seed_video(self.channel([self.admin_id]))
        stream = f"/api/videos/{VIDEO_ID}/stream"
        for byte_range, expected_range, expected_body in (
            ("bytes=2-5", "bytes 2-5/16", b"2345"),
            ("bytes=-3", "bytes 13-15/16", b"def"),
        ):
            with (
                self.subTest(byte_range=byte_range),
                self.admin.get(stream, headers={"Range": byte_range}) as response,
            ):
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.headers["Content-Range"], expected_range)
                self.assertEqual(response.get_data(), expected_body)
        with self.admin.get(stream, headers={"Range": "bytes=16-"}) as response:
            self.assertEqual(response.status_code, 416)
            self.assertEqual(response.headers["Content-Range"], "bytes */16")

    def test_signed_cast_without_cookies_rejects_tampering_and_video_substitution(self):
        channel = self.channel([self.admin_id])
        self.seed_video(channel)
        self.seed_video(channel, OTHER_ID, b"other video")
        receiver = self.app.test_client(use_cookies=False)
        self.assert_denied(receiver.get(f"/api/videos/{VIDEO_ID}/stream"), 401)
        self.assert_denied(receiver.post(f"/api/videos/{VIDEO_ID}/cast", json={}), 401)
        url = self.request(self.admin, "POST", f"/api/videos/{VIDEO_ID}/cast", {})[
            "url"
        ]
        self.assertTrue(url.startswith("/api/"))
        origin = "https://receiver.example"
        with receiver.get(
            url, headers={"Origin": origin, "Range": "bytes=0-3"}
        ) as response:
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.headers.get("Access-Control-Allow-Origin"), "*")
            self.assertEqual(response.get_data(), b"0123")
        replacement = "A" if url[-4] != "A" else "B"
        self.assert_denied(receiver.get(url[:-4] + replacement + url[-3:]))
        self.assert_denied(
            receiver.get(url.replace(f"/{VIDEO_ID}/", f"/{OTHER_ID}/", 1))
        )

    def test_revoking_assignment_blocks_streams_progress_and_existing_cast_url(self):
        kid_id, kid = self.kid("kid")
        channel = self.channel([kid_id])
        self.seed_video(channel)
        path = f"/api/videos/{VIDEO_ID}"
        url = self.request(kid, "POST", f"{path}/cast", {})["url"]
        self.request(self.admin, "PUT", f"/api/channels/{channel}", {"user_ids": []})

        self.assertEqual(self.library(kid), {"channels": [], "videos": []})
        self.assert_denied(kid.get(f"{path}/stream"))
        self.assert_denied(kid.post(f"{path}/cast", json={}))
        self.assert_denied(
            kid.post(
                f"{path}/progress",
                json={"position": 1, "duration": 10, "watched": False},
            )
        )
        self.assert_denied(self.app.test_client(use_cookies=False).get(url))

    def test_storage_delete_removes_only_selected_media_from_disk_and_catalog(self):
        channel = self.channel([self.admin_id])
        self.seed_video(channel)
        self.seed_video(channel, OTHER_ID, b"keep")
        self.assertEqual(self.request(self.admin, "GET", "/api/storage")["used"], 20)
        self.request(self.admin, "POST", "/api/storage/delete", {"ids": [VIDEO_ID]})

        storage = self.request(self.admin, "GET", "/api/storage")
        self.assertEqual(storage["used"], 4)
        self.assertEqual([video["id"] for video in storage["videos"]], [OTHER_ID])
        self.assertEqual(
            [video["id"] for video in self.library(self.admin)["videos"]], [OTHER_ID]
        )
        self.assertFalse((self.db.MEDIA / f"{VIDEO_ID}.mp4").exists())
        self.assertEqual((self.db.MEDIA / f"{OTHER_ID}.mp4").read_bytes(), b"keep")
        self.assert_denied(self.admin.get(f"/api/videos/{VIDEO_ID}/stream"))
