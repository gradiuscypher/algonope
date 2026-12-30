import importlib
import json
import unittest
from unittest.mock import patch

try:
    from .test_app import OTHER_ID, VIDEO_ID, AppFixture
except ImportError:
    from test_app import OTHER_ID, VIDEO_ID, AppFixture


class ErrorTests(AppFixture, unittest.TestCase):
    def assert_error_record(self, captured, response, code, endpoint):
        self.assertEqual(len(captured.records), 1, captured.output)
        message = captured.records[0].getMessage()
        self.assertNotIn("\n", message)
        record = json.loads(message)
        request_id = response.headers["X-Request-ID"]
        self.assertRegex(request_id, r"^[0-9a-f]{32}$")
        self.assertEqual(record["request_id"], request_id)
        self.assertEqual(record["event"], "request_error")
        self.assertEqual(record["status"], response.status_code)
        self.assertEqual(record["endpoint"], endpoint)
        self.assertEqual(record["code"], response.headers["X-Error-Code"])
        self.assertEqual(record["code"], code)
        return record

    def test_unexpected_error_correlates_without_logging_path_or_exception_text(self):
        def fail_view(**_):
            raise RuntimeError("raw-exception\n/private/exception-file")

        endpoint = "library.cast_stream"
        with (
            patch.dict(self.app.view_functions, {endpoint: fail_view}),
            self.assertLogs(self.app.logger) as captured,
        ):
            response = self.admin.get(
                "/api/videos/private-video/cast/private-token?query=private-query",
                headers={"X-Request-ID": "untrusted-request-id"},
            )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.get_json(), {"error": "Internal server error."})
        record = self.assert_error_record(
            captured, response, "internal_error", endpoint
        )
        self.assertEqual(record["method"], "GET")
        self.assertEqual(record["exception_type"], "RuntimeError")
        self.assertTrue(
            any(
                frame["function"] == "fail_view" and frame["line"] > 0
                for frame in record["frames"]
            )
        )
        for private in (
            "private-video",
            "private-token",
            "private-query",
            "untrusted-request-id",
            "raw-exception",
            "exception-file",
            "test_errors.py",
        ):
            self.assertNotIn(private, captured.output[0])

        with self.assertLogs(self.app.logger) as captured:
            missing = self.admin.get("/api/private-missing-route")
        self.assertEqual(missing.status_code, 404)
        self.assert_error_record(captured, missing, "not_found", "unmatched")
        self.assertNotIn("private-missing-route", captured.output[0])
        self.assertNotEqual(
            missing.headers["X-Request-ID"], response.headers["X-Request-ID"]
        )

    def test_routing_errors_preserve_status_and_allow_before_body_validation(self):
        for path, expected, allowed in (
            ("/api/queue", 405, {"GET", "HEAD", "OPTIONS"}),
            ("/api/storage/retry", 405, {"POST", "OPTIONS"}),
            ("/api/private-missing-route", 404, set()),
        ):
            with self.subTest(path=path):
                with self.assertLogs(self.app.logger) as captured:
                    response = self.admin.patch(path)
                self.assertEqual(response.status_code, expected)
                self.assertIsInstance(response.get_json()["error"], str)
                self.assertEqual(set(response.allow), allowed)
                self.assert_error_record(
                    captured,
                    response,
                    "method_not_allowed" if expected == 405 else "not_found",
                    "unmatched",
                )
                self.assertNotIn("private-missing-route", captured.output[0])

        with self.assertLogs(self.app.logger) as captured:
            response = self.admin.post("/api/storage/retry")
        self.assertEqual(response.status_code, 415)
        self.assert_error_record(
            captured, response, "unsupported_media_type", "library.retry_storage"
        )

    def test_queue_expiry_and_storage_retry_conflict_have_correlated_errors(self):
        with self.assertLogs(self.app.logger) as captured:
            response = self.app.test_client().get("/api/queue")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assert_error_record(
            captured, response, "unauthorized", "settings.queue_status"
        )

        with self.assertLogs(self.app.logger) as captured:
            response = self.admin.post(
                "/api/storage/retry", json={"video_id": "private-video"}
            )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.get_json(),
            {"error": "Only failed downloads can be retried. Refresh storage."},
        )
        self.assert_error_record(
            captured, response, "conflict", "library.retry_storage"
        )
        self.assertNotIn("private-video", captured.output[0])

    def test_busy_channel_lookup_logs_reason_without_source_or_message(self):
        diagnostic = "stage=extractor_lock cause=lock_held operation=lookup"
        self.resolve.side_effect = self.youtube.Busy(
            "private-busy-message", diagnostic=diagnostic
        )
        with self.assertLogs(self.app.logger) as captured:
            response = self.admin.post(
                "/api/channels",
                json={"source": "@private-source", "user_ids": [self.admin_id]},
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": "private-busy-message"})
        record = self.assert_error_record(
            captured, response, "extractor_busy", "channels.add_channel"
        )
        self.assertEqual(record["method"], "POST")
        self.assertEqual(record["detail"], diagnostic)
        self.assertNotIn("private-source", captured.output[0])
        self.assertNotIn("private-busy-message", captured.output[0])

    def test_non_abort_login_limit_logs_without_credentials(self):
        auth = importlib.import_module("auth")
        with (
            patch.object(auth, "_reserve_login", return_value=17),
            self.assertLogs(self.app.logger) as captured,
        ):
            response = self.admin.post(
                "/api/login",
                json={"username": "private-user", "password": "private-password"},
            )
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "17")
        self.assertIn("error", response.get_json())
        self.assert_error_record(captured, response, "rate_limited", "auth.login")
        self.assertNotIn("private-user", captured.output[0])
        self.assertNotIn("private-password", captured.output[0])

    def test_storage_delete_reports_one_error_without_paths_when_multiple_files_fail(
        self,
    ):
        channel = self.channel([self.admin_id])
        for video_id in (VIDEO_ID, OTHER_ID):
            self.seed_video(channel, video_id)
            path = self.db.MEDIA / f"{video_id}.mp4"
            path.unlink()
            path.mkdir()
        with self.assertLogs(self.app.logger) as captured:
            response = self.admin.post(
                "/api/storage/delete", json={"ids": [VIDEO_ID, OTHER_ID]}
            )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            response.get_json(),
            {"error": "Some selected video files could not be deleted."},
        )
        record = self.assert_error_record(
            captured, response, "storage_delete_failed", "library.delete_storage"
        )
        self.assertEqual(record["exception_type"], "IsADirectoryError")
        for private in (VIDEO_ID, OTHER_ID, str(self.db.MEDIA)):
            self.assertNotIn(private, captured.output[0])

    def test_client_reports_require_authentication_and_log_only_enum_values(self):
        valid = {"operation": "cast", "code": "timeout"}
        guest = self.app.test_client()
        with self.assertLogs(self.app.logger) as captured:
            response = guest.post("/api/client-errors", json=valid)
        self.assertEqual(response.status_code, 401)
        self.assert_error_record(captured, response, "unauthorized", "client_errors")
        self.assertNotIn("timeout", captured.output[0])

        with self.assertLogs(self.app.logger) as captured:
            response = self.admin.post("/api/client-errors", json=valid)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {})
        self.assertEqual(len(captured.records), 1)
        report = json.loads(captured.records[0].getMessage())
        self.assertEqual(report["event"], "client_error")
        self.assertEqual(report["operation"], "cast")
        self.assertEqual(report["code"], "timeout")
        self.assertEqual(report["request_id"], response.headers["X-Request-ID"])

        for body, status, code in (
            ({**valid, "operation": "private-operation"}, 400, "invalid_request"),
            ({**valid, "code": "private-code"}, 400, "invalid_request"),
            ({**valid, "detail": "private-extra"}, 400, "invalid_request"),
            ({**valid, "code": ["private-list"]}, 400, "invalid_request"),
            ({**valid, "detail": "private-long" * 100}, 413, "payload_too_large"),
        ):
            with self.subTest(status=status, code=code):
                with self.assertLogs(self.app.logger) as captured:
                    response = self.admin.post("/api/client-errors", json=body)
                self.assertEqual(response.status_code, status)
                self.assert_error_record(captured, response, code, "client_errors")
                self.assertNotIn("private-", captured.output[0])

    def test_excess_client_reports_do_not_flood_logs_or_trigger_retry_responses(self):
        app_module = importlib.import_module("app")
        reports = 30
        with (
            patch.object(app_module, "monotonic", return_value=100),
            self.assertLogs(self.app.logger) as captured,
        ):
            for _ in range(reports):
                response = self.admin.post(
                    "/api/client-errors",
                    json={"operation": "cast", "code": "timeout"},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json(), {})
        self.assertLess(len(captured.records), reports)
