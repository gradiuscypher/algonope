import importlib
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from yt_dlp.utils import DownloadError

if __package__:
    from .test_app import MEDIA_BYTES, OTHER_ID, VIDEO_ID, AppFixture
else:
    from test_app import MEDIA_BYTES, OTHER_ID, VIDEO_ID, AppFixture


CHANNEL_ID = "UC" + "A" * 22
FOREIGN_CHANNEL_ID = "UC" + "B" * 22
LEAP_DAY = 1_709_164_800
UPSTREAM_DETAIL = "private continuation URL and token"


def channel_url(channel_id=CHANNEL_ID):
    return f"https://www.youtube.com/channel/{channel_id}/videos"


def playlist(entries, channel_id=CHANNEL_ID):
    return {
        "_type": "playlist",
        "id": channel_id,
        "channel_id": channel_id,
        "webpage_url": channel_url(channel_id),
        "entries": iter(entries),
    }


def entry(video_id, title, **metadata):
    return {
        "_type": "url",
        "ie_key": "Youtube",
        "id": video_id,
        "title": title,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        **metadata,
    }


class CatalogFixture(AppFixture):
    def setUp(self):
        super().setUp()
        self.youtube_catalog = importlib.import_module("youtube_catalog")
        self.extract = Mock(side_effect=AssertionError("unexpected catalog extraction"))
        extractor = SimpleNamespace(
            add_info_extractor=Mock(), extract_info=self.extract
        )
        self.enterContext(
            patch.object(
                self.youtube_catalog, "YoutubeDL", return_value=nullcontext(extractor)
            )
        )

    def listing(self, entries, channel_id=CHANNEL_ID):
        self.extract.side_effect = None
        self.extract.return_value = playlist(entries, channel_id)


class YouTubeCatalogTests(CatalogFixture, unittest.TestCase):
    def test_non_channel_identifier_is_rejected_before_extraction(self):
        with self.assertRaises(ValueError):
            list(
                self.youtube_catalog.uploads(
                    "https://www.youtube.com/watch?v=shared00001"
                )
            )
        self.extract.assert_not_called()

    def test_uploads_stream_the_canonical_videos_tab_with_real_dates_when_known(self):
        visited = []

        def entries():
            visited.append(VIDEO_ID)
            yield entry(VIDEO_ID, "Leap day", upload_date="20240229")
            visited.append(OTHER_ID)
            yield entry(OTHER_ID, "Timed update", timestamp=1_612_345_678)
            yield entry("undated0001", "Undated", upload_date="20230229")

        self.listing(entries())
        uploads = self.youtube_catalog.uploads(CHANNEL_ID)
        self.addCleanup(uploads.close)
        self.assertEqual(next(uploads), (VIDEO_ID, "Leap day", LEAP_DAY))
        self.assertEqual(visited, [VIDEO_ID])
        self.extract.assert_called_once_with(
            channel_url(), download=False, process=False
        )
        self.assertEqual(
            list(uploads),
            [(OTHER_ID, "Timed update", 1_612_345_678), ("undated0001", "Undated", 0)],
        )

    def test_foreign_playlist_is_rejected_before_its_entries_are_read(self):
        for metadata in (
            {"channel_id": FOREIGN_CHANNEL_ID},
            {"webpage_url": channel_url(FOREIGN_CHANNEL_ID)},
        ):
            with self.subTest(**metadata):
                consume = Mock(return_value=None)
                self.listing(iter(consume, None))
                self.extract.return_value.update(metadata)
                with self.assertRaises(self.youtube.YouTubeError):
                    list(self.youtube_catalog.uploads(CHANNEL_ID))
                consume.assert_not_called()

    def test_foreign_unavailable_and_non_upload_entries_are_not_listed(self):
        self.listing(
            [
                entry("foreign0001", "Foreign upload", channel_id=FOREIGN_CHANNEL_ID),
                entry("private0001", "Private upload", availability="private"),
                entry("live0000001", "Live stream", live_status="is_live"),
                entry("future00001", "Upcoming stream", live_status="is_upcoming"),
                entry("invalid-id", "Invalid ID"),
                entry("offsite0001", "Offsite", url="https://example.com/watch"),
                entry(VIDEO_ID, "Assigned upload", channel_id=CHANNEL_ID),
            ]
        )
        self.assertEqual(
            list(self.youtube_catalog.uploads(CHANNEL_ID)),
            [(VIDEO_ID, "Assigned upload", 0)],
        )

    def test_late_extractor_error_is_not_mistaken_for_end_of_playlist(self):
        def entries():
            yield entry(VIDEO_ID, "Visible upload")
            raise DownloadError(UPSTREAM_DETAIL)

        self.listing(entries())
        uploads = self.youtube_catalog.uploads(CHANNEL_ID)
        self.addCleanup(uploads.close)
        self.assertEqual(next(uploads), (VIDEO_ID, "Visible upload", 0))
        with self.assertRaises(self.youtube.YouTubeError) as raised:
            next(uploads)
        self.assertNotIn(UPSTREAM_DETAIL, str(raised.exception))
        self.assertNotIn(UPSTREAM_DETAIL, raised.exception.diagnostic)


class YouTubeCatalogPagingTests(unittest.TestCase):
    @staticmethod
    def rich_upload(video_id, title):
        return {
            "richItemRenderer": {
                "content": {
                    "videoRenderer": {
                        "videoId": video_id,
                        "title": {"simpleText": title},
                    }
                }
            }
        }

    @staticmethod
    def continuation(token):
        return {
            "continuationItemRenderer": {
                "continuationEndpoint": {"continuationCommand": {"token": token}}
            }
        }

    @staticmethod
    def page(*items):
        return {
            "onResponseReceivedActions": [
                {"appendContinuationItemsAction": {"continuationItems": list(items)}}
            ]
        }

    def uploads(self, *pages):
        catalog = importlib.import_module("youtube_catalog")
        tab = {
            "selected": True,
            "title": "Videos",
            "content": {
                "richGridRenderer": {
                    "contents": [
                        self.rich_upload(VIDEO_ID, "Newest"),
                        self.continuation("second-page"),
                    ]
                }
            },
        }
        data = {
            "metadata": {"channelMetadataRenderer": {"externalId": CHANNEL_ID}},
            "contents": {
                "twoColumnBrowseResultsRenderer": {"tabs": [{"tabRenderer": tab}]}
            },
        }
        self.enterContext(
            patch.object(catalog.YoutubeTabIE, "_extract_data", return_value=(data, {}))
        )
        self.enterContext(
            patch.object(catalog.YoutubeTabIE, "_call_api", side_effect=pages)
        )
        return catalog.uploads(CHANNEL_ID)

    def test_paging_passes_a_shelf_before_the_uploads_in_a_continuation(self):
        uploads = self.uploads(
            self.page(
                {"richSectionRenderer": {"content": {"richShelfRenderer": {}}}},
                self.rich_upload(OTHER_ID, "Older"),
                self.continuation("last-page"),
            ),
            self.page(self.rich_upload("last0000001", "Oldest")),
        )
        self.assertEqual(
            list(uploads),
            [
                (VIDEO_ID, "Newest", 0),
                (OTHER_ID, "Older", 0),
                ("last0000001", "Oldest", 0),
            ],
        )

    def test_incomplete_continuation_is_retried_instead_of_accepting_truncation(self):
        uploads = self.uploads(
            {"continuationContents": {"unrelatedRenderer": {"contents": []}}},
            self.page(self.rich_upload(OTHER_ID, "Older")),
        )
        self.assertEqual(
            list(uploads), [(VIDEO_ID, "Newest", 0), (OTHER_ID, "Older", 0)]
        )

    def test_repeated_incomplete_continuation_is_an_error(self):
        incomplete = {"continuationContents": {"unrelatedRenderer": {"contents": []}}}
        uploads = self.uploads(incomplete, incomplete)
        self.addCleanup(uploads.close)
        self.assertEqual(next(uploads), (VIDEO_ID, "Newest", 0))
        youtube = importlib.import_module("youtube")
        with self.assertRaises(youtube.YouTubeError):
            next(uploads)

    def test_malformed_renderer_fails_the_index_without_crashing_the_worker(self):
        uploads = self.uploads(
            self.page({"richItemRenderer": {"content": {"videoRenderer": "invalid"}}})
        )
        self.addCleanup(uploads.close)
        self.assertEqual(next(uploads), (VIDEO_ID, "Newest", 0))
        youtube = importlib.import_module("youtube")
        with self.assertRaises(youtube.YouTubeError):
            next(uploads)


class YouTubeDownloadDateTests(unittest.TestCase):
    def test_uses_the_upload_date_emitted_by_the_media_extractor(self):
        youtube = importlib.import_module("youtube")
        stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for upload_date, published in (("20240229", LEAP_DAY), ("NA", 0), (None, 0)):

            def extract(args, _timeout, *, date=upload_date):
                output = Path(args[args.index("--output") + 1])
                output.write_bytes(MEDIA_BYTES)
                offset = args.index("--print-to-file")
                self.assertEqual(args[offset + 1], "after_move:%(upload_date)s")
                if date is not None:
                    Path(args[offset + 2]).write_text(f"{date}\n", encoding="utf-8")

            with (
                self.subTest(upload_date=upload_date),
                patch.object(youtube, "_run", side_effect=extract),
            ):
                path = stage / f"{upload_date}.mp4"
                self.assertEqual(youtube.download(VIDEO_ID, path), published)
                self.assertEqual(path.read_bytes(), MEDIA_BYTES)
