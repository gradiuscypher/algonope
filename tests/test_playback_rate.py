import importlib
import unittest

if __package__:
    from .test_app import PASSWORD, VIDEO_ID, AppFixture
else:
    from test_app import PASSWORD, VIDEO_ID, AppFixture


class PlaybackRateTests(AppFixture, unittest.TestCase):
    def rates(self, client):
        return {
            channel["id"]: channel["playback_rate"]
            for channel in self.library(client)["channels"]
        }

    def test_rates_are_independent_per_account_and_channel(self):
        kid_id, kid = self.kid("child")
        shared = self.channel([self.admin_id, kid_id])
        other = self.channel([self.admin_id, kid_id], "B")
        path = f"/api/channels/{shared}/playback-rate"
        defaults = {shared: 1, other: 1}
        self.assertEqual(self.rates(self.admin), defaults)
        self.assertEqual(self.rates(kid), defaults)

        for client, rate in ((self.admin, 0.25), (kid, 2)):
            expected = {"playback_rate": rate}
            self.assertEqual(self.request(client, "PUT", path, expected), expected)
        self.assertEqual(self.rates(self.admin), {shared: 0.25, other: 1})
        self.assertEqual(self.rates(kid), {shared: 2, other: 1})

    def test_stale_player_cannot_write_to_another_signed_in_viewer(self):
        kid_id, kid = self.kid("child")
        channel = self.channel([self.admin_id, kid_id])
        self.seed_video(channel)
        before = self.library(kid)
        path = f"/api/videos/{VIDEO_ID}"
        for method, endpoint, body in (
            (
                "POST",
                f"{path}/progress",
                {"position": 4, "duration": 9, "watched": False},
            ),
            ("POST", f"{path}/cast", {}),
            ("PUT", f"/api/channels/{channel}/playback-rate", {"playback_rate": 1.5}),
        ):
            with self.subTest(endpoint=endpoint):
                response = kid.open(
                    endpoint,
                    method=method,
                    json=body,
                    headers={"X-Algonope-Viewer": str(self.admin_id)},
                )
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.headers["X-Error-Code"], "viewer_changed")
        self.assertEqual(self.library(kid), before)

    def test_latest_rate_survives_app_startup_without_changing_progress(self):
        channel = self.channel([self.admin_id])
        self.seed_video(channel)
        self.request(
            self.admin,
            "POST",
            f"/api/videos/{VIDEO_ID}/progress",
            {"position": 5, "duration": 20, "watched": False},
        )
        videos = self.library(self.admin)["videos"]
        path = f"/api/channels/{channel}/playback-rate"
        for rate in (1.25, 1.75):
            self.request(self.admin, "PUT", path, {"playback_rate": rate})

        client = importlib.import_module("app").create_app().test_client()
        self.request(
            client, "POST", "/api/login", {"username": "parent", "password": PASSWORD}
        )
        self.assertEqual(self.rates(client), {channel: 1.75})
        self.assertEqual(self.library(client)["videos"], videos)

    def test_invalid_rates_leave_the_saved_rate_unchanged(self):
        channel = self.channel([self.admin_id])
        path = f"/api/channels/{channel}/playback-rate"
        self.request(self.admin, "PUT", path, {"playback_rate": 1.5})
        invalid_values = (
            True,
            False,
            "1.5",
            None,
            [],
            {},
            0.24,
            2.01,
            2.5,
            3,
            4,
            2**100,
            float("nan"),
            float("inf"),
            -float("inf"),
        )
        for body in [{}, []] + [{"playback_rate": value} for value in invalid_values]:
            with self.subTest(body=body):
                self.assert_denied(self.admin.put(path, json=body), 400)
                self.assertEqual(self.rates(self.admin), {channel: 1.5})

    def test_revocation_blocks_reads_and_writes_without_resetting_rate(self):
        kid_id, kid = self.kid("child")
        channel = self.channel([kid_id])
        assignment_path = f"/api/channels/{channel}"
        path = f"{assignment_path}/playback-rate"
        saved = {"playback_rate": 1.5}
        self.assert_denied(self.app.test_client().put(path, json=saved), 401)
        self.assert_denied(self.admin.put(path, json=saved))
        self.request(kid, "PUT", path, saved)

        self.request(self.admin, "PUT", assignment_path, {"user_ids": [self.admin_id]})
        self.assertEqual(self.rates(kid), {})
        self.assert_denied(kid.put(path, json={"playback_rate": 2}))
        self.assertEqual(self.rates(self.admin), {channel: 1})

        self.request(
            self.admin, "PUT", assignment_path, {"user_ids": [self.admin_id, kid_id]}
        )
        self.assertEqual(self.rates(kid), {channel: 1.5})
