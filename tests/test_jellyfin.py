import http.client
import importlib
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree

from PIL import Image

if __package__:
    from .test_app import OTHER_ID, VIDEO_ID, AppFixture
else:
    from test_app import OTHER_ID, VIDEO_ID, AppFixture


def jpeg(color):
    with BytesIO() as out, Image.new("RGB", (2, 2), color) as image:
        image.save(out, format="JPEG")
        return out.getvalue()


ARTWORK = {
    kind: jpeg(color)
    for kind, color in (
        ("poster", "red"),
        ("fanart", "green"),
        ("thumb", "blue"),
    )
}


def fetch_artwork(_youtube_id, _video_id, wanted=None):
    return ARTWORK if wanted is None else {kind: ARTWORK[kind] for kind in wanted}


def thumbnail(episode):
    return episode.with_name(f"{episode.stem}-thumb.jpg")


class JellyfinTests(AppFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.jellyfin = importlib.import_module("jellyfin")
        self.root = self.db.MEDIA.parent / "jellyfin"
        self.channel_id = self.channel([self.admin_id])
        self.seed_video(self.channel_id)
        self.fetch.side_effect = fetch_artwork

    def media(self, video_id=VIDEO_ID):
        return self.db.MEDIA / f"{video_id}.mp4"

    def episode(self, video_id=VIDEO_ID):
        matches = [
            path
            for path in self.root.rglob("*.mp4")
            if path.stem.endswith(f" [{video_id}]")
        ]
        self.assertEqual(len(matches), 1, matches)
        return matches[0]

    def assert_unpublished(self, video_id):
        self.assertFalse(self.media(video_id).exists())
        self.assertEqual(
            [path for path in self.root.rglob("*") if f" [{video_id}]" in path.name],
            [],
        )

    def test_publishes_hardlink_with_locked_xml_metadata_and_artwork(self):
        channel_name = 'Tools & <Tech> "Live"'
        title = 'A <b>bold</b> & "curious" episode'
        with closing(self.db.connect()) as db, db:
            db.execute(
                "UPDATE channels SET name = ? WHERE id = ?",
                (channel_name, self.channel_id),
            )
            db.execute("UPDATE videos SET title = ? WHERE id = ?", (title, VIDEO_ID))

        self.jellyfin.publish(VIDEO_ID)

        episode = self.episode()
        self.assertFalse(episode.is_symlink())
        self.assertTrue(episode.samefile(self.media()))
        self.assertTrue(
            episode.name.startswith("S2023E01 - 2023-11-14 - "), episode.name
        )
        series_nfo = ElementTree.parse(episode.parent / "tvshow.nfo").getroot()
        episode_nfo = ElementTree.parse(episode.with_suffix(".nfo")).getroot()
        for nfo, tag, expected_title in (
            (series_nfo, "tvshow", channel_name),
            (episode_nfo, "episodedetails", title),
        ):
            with self.subTest(nfo=tag):
                self.assertEqual(nfo.tag, tag)
                self.assertEqual(nfo.findtext("title"), expected_title)
                self.assertEqual(nfo.findtext("lockdata"), "true")
        self.assertEqual(episode_nfo.findtext("aired"), "2023-11-14")
        self.assertEqual(episode_nfo.findtext("season"), "2023")
        self.assertEqual(episode_nfo.findtext("episode"), "1")
        self.assertEqual(
            (episode.parent / "poster.jpg").read_bytes(), ARTWORK["poster"]
        )
        self.assertEqual(
            (episode.parent / "fanart.jpg").read_bytes(), ARTWORK["fanart"]
        )
        self.assertEqual(thumbnail(episode).read_bytes(), ARTWORK["thumb"])

    def test_same_day_numbers_survive_backfill_and_deletion(self):
        self.seed_video(self.channel_id, OTHER_ID)
        first = self.jellyfin.publish(VIDEO_ID)
        second = self.jellyfin.publish(OTHER_ID)
        self.assertEqual(
            ElementTree.parse(first.with_suffix(".nfo")).findtext("episode"), "1"
        )
        self.assertEqual(
            ElementTree.parse(second.with_suffix(".nfo")).findtext("episode"), "2"
        )
        self.assertTrue(second.name.startswith("S2023E02 - "))
        self.request(self.admin, "POST", "/api/storage/delete", {"ids": [VIDEO_ID]})
        self.seed_video(self.channel_id, "third000001")
        self.jellyfin.backfill()
        self.assertEqual(self.episode(OTHER_ID), second)
        self.assertTrue(self.episode("third000001").name.startswith("S2023E03 - "))

    def test_unknown_upload_dates_have_distinct_numbers_in_season_zero(self):
        self.seed_video(self.channel_id, OTHER_ID)
        with closing(self.db.connect()) as db, db:
            db.executemany(
                "UPDATE videos SET published = ? WHERE id = ?",
                [(0, VIDEO_ID), ("unknown", OTHER_ID)],
            )
        self.assertEqual(self.jellyfin.backfill(), 2)
        self.assertEqual(
            {path.name.split(" - ")[0] for path in self.root.rglob("*.mp4")},
            {"S00E01", "S00E02"},
        )
        for video_id in (VIDEO_ID, OTHER_ID):
            nfo = ElementTree.parse(self.episode(video_id).with_suffix(".nfo"))
            self.assertIsNone(nfo.find("aired"))

    def test_repair_replaces_legacy_date_only_episode_without_losing_art(self):
        path = self.jellyfin.publish(VIDEO_ID)
        legacy = path.with_name(path.name.split(" - ", 1)[1])
        path.rename(legacy)
        path.with_suffix(".nfo").rename(legacy.with_suffix(".nfo"))
        thumbnail(path).rename(thumbnail(legacy))
        self.fetch.reset_mock()
        self.jellyfin.backfill()
        self.assertEqual(self.episode(), path)
        self.assertFalse(legacy.with_suffix(".nfo").exists())
        self.assertFalse(thumbnail(legacy).exists())
        self.assertEqual(thumbnail(path).read_bytes(), ARTWORK["thumb"])
        self.fetch.assert_not_called()

    def test_backfill_is_idempotent_and_skips_non_ready_rows(self):
        deleted_id = "deleted0001"
        self.seed_video(self.channel_id, OTHER_ID)
        self.seed_video(self.channel_id, deleted_id)
        with closing(self.db.connect()) as db, db:
            db.execute("UPDATE videos SET status = 'pending' WHERE id = ?", (OTHER_ID,))
            db.execute(
                "UPDATE videos SET status = 'deleted' WHERE id = ?", (deleted_id,)
            )

        self.jellyfin.backfill()
        episode = self.episode()
        nfo = episode.with_suffix(".nfo")
        nfo.write_text("stale metadata", encoding="utf-8")
        self.fetch.reset_mock()

        self.jellyfin.backfill()

        self.assertEqual(set(self.root.rglob("*.mp4")), {episode})
        self.assertTrue(episode.samefile(self.media()))
        self.assertEqual(ElementTree.parse(nfo).findtext("title"), f"Video {VIDEO_ID}")
        self.fetch.assert_not_called()

    def test_republish_retires_episode_names_after_a_title_correction(self):
        self.jellyfin.publish(VIDEO_ID)
        previous = self.episode()

        with closing(self.db.connect()) as db, db:
            db.execute(
                "UPDATE videos SET title = 'Corrected title' WHERE id = ?", (VIDEO_ID,)
            )
        self.jellyfin.publish(VIDEO_ID)

        episode = self.episode()
        self.assertNotEqual(episode, previous)
        self.assertTrue(episode.samefile(self.media()))
        self.assertEqual(
            ElementTree.parse(episode.with_suffix(".nfo")).findtext("title"),
            "Corrected title",
        )
        self.assertFalse(previous.with_suffix(".nfo").exists())
        self.assertFalse(thumbnail(previous).exists())
        self.assertEqual(thumbnail(episode).read_bytes(), ARTWORK["thumb"])

    def test_metadata_write_failure_preserves_previous_export_and_season_number(self):
        previous = self.jellyfin.publish(VIDEO_ID)
        self.seed_video(self.channel_id, OTHER_ID)
        with closing(self.db.connect()) as db, db:
            db.execute(
                "UPDATE videos SET published = ? WHERE id = ?",
                (1_704_067_200, VIDEO_ID),
            )
        corrected = previous.with_name(
            previous.name.replace("S2023E01 - 2023-11-14", "S2024E01 - 2024-01-01")
        )
        blocked_nfo = corrected.with_suffix(".nfo")
        blocked_nfo.mkdir()
        with self.assertLogs("jellyfin", level="WARNING"):
            self.assertIsNone(self.jellyfin.publish(VIDEO_ID))

        self.assertEqual(self.episode(), previous)
        self.assertEqual(
            ElementTree.parse(previous.with_suffix(".nfo")).findtext("title"),
            f"Video {VIDEO_ID}",
        )
        self.assertEqual(thumbnail(previous).read_bytes(), ARTWORK["thumb"])
        self.assertTrue(self.jellyfin.publish(OTHER_ID).name.startswith("S2023E02 - "))

        blocked_nfo.rmdir()
        self.assertEqual(self.jellyfin.backfill(), 2)
        self.assertEqual(self.episode(), corrected)

    def test_backfill_does_not_replace_good_export_with_truncated_media(self):
        previous = self.jellyfin.publish(VIDEO_ID)
        original = previous.read_bytes()
        replacement = self.media().with_suffix(".tmp")
        replacement.write_bytes(b"short")
        replacement.replace(self.media())

        with self.assertLogs("jellyfin", level="WARNING"):
            self.assertEqual(self.jellyfin.backfill(), 0)

        self.assertEqual(self.episode(), previous)
        self.assertFalse(previous.samefile(self.media()))
        self.assertEqual(previous.read_bytes(), original)

    def test_backfill_repairs_empty_artwork_without_refetching_good_art(self):
        episode = self.jellyfin.publish(VIDEO_ID)
        thumbnail(episode).write_bytes(b"")
        self.fetch.reset_mock()

        self.assertEqual(self.jellyfin.backfill(), 1)

        self.fetch.assert_called_once_with("UC" + "A" * 22, VIDEO_ID, {"thumb"})
        self.assertEqual(thumbnail(episode).read_bytes(), ARTWORK["thumb"])

    def test_unsafe_long_names_stay_in_library_and_same_titles_do_not_collide(self):
        name = '../Outside\\<capture>: "?|*' + "é" * 180
        self.seed_video(self.channel_id, OTHER_ID, content=b"different video")
        with closing(self.db.connect()) as db, db:
            db.execute(
                "UPDATE channels SET name = ? WHERE id = ?", (name, self.channel_id)
            )
            db.execute(
                "UPDATE videos SET title = ? WHERE channel_id = ?",
                (name, self.channel_id),
            )

        self.jellyfin.publish(VIDEO_ID)
        self.jellyfin.publish(OTHER_ID)

        first, second = self.episode(), self.episode(OTHER_ID)
        self.assertNotEqual(first, second)
        self.assertEqual(first.parent, second.parent)
        self.assertEqual(first.parent.parent, self.root)
        for component in (first.parent.name, first.name, second.name):
            with self.subTest(component=component):
                self.assertTrue(set(component).isdisjoint('<>:"/\\|?*'))
                self.assertLessEqual(len(component.encode("utf-8")), 255)
        self.assertTrue(first.samefile(self.media()))
        self.assertTrue(second.samefile(self.media(OTHER_ID)))
        self.assertTrue(thumbnail(first).is_file())
        self.assertTrue(thumbnail(second).is_file())

    def test_storage_deletion_removes_only_selected_episode_and_sidecars(self):
        self.seed_video(self.channel_id, OTHER_ID)
        self.jellyfin.publish(VIDEO_ID)
        self.jellyfin.publish(OTHER_ID)
        selected = self.episode()
        remaining = self.episode(OTHER_ID)
        self.assertTrue(thumbnail(selected).is_file())

        self.request(self.admin, "POST", "/api/storage/delete", {"ids": [VIDEO_ID]})

        self.assert_unpublished(VIDEO_ID)
        self.assertTrue(remaining.samefile(self.media(OTHER_ID)))
        self.assertTrue(remaining.with_suffix(".nfo").is_file())
        self.assertTrue((remaining.parent / "tvshow.nfo").is_file())
        self.assertTrue((remaining.parent / "poster.jpg").is_file())

    def test_storage_deletion_retires_exports_in_all_matching_show_directories(self):
        episode = self.jellyfin.publish(VIDEO_ID)
        tag = episode.parent.name.rsplit(" ", 1)[-1]
        previous_show = self.root / f"Previous channel title {tag}"
        previous_show.mkdir()
        (previous_show / episode.name).hardlink_to(episode)
        (previous_show / episode.with_suffix(".nfo").name).write_bytes(
            episode.with_suffix(".nfo").read_bytes()
        )
        (previous_show / thumbnail(episode).name).write_bytes(ARTWORK["thumb"])

        self.request(self.admin, "POST", "/api/storage/delete", {"ids": [VIDEO_ID]})

        self.assert_unpublished(VIDEO_ID)

    def test_inflight_artwork_cannot_resurrect_a_deleted_episode(self):
        self.seed_video(self.channel_id, OTHER_ID)
        self.jellyfin.publish(OTHER_ID)
        remaining = self.episode(OTHER_ID)
        fetching = Event()
        release = Event()

        def fetch_after_deletion(_youtube_id, _video_id, wanted=None):
            fetching.set()
            release.wait()
            return {"thumb": ARTWORK["thumb"]}

        self.fetch.side_effect = fetch_after_deletion
        with ThreadPoolExecutor(max_workers=1) as executor:
            publish = executor.submit(self.jellyfin.publish, VIDEO_ID)
            try:
                self.assertTrue(
                    fetching.wait(timeout=5), "publisher did not request artwork"
                )
                self.request(
                    self.admin, "POST", "/api/storage/delete", {"ids": [VIDEO_ID]}
                )
            finally:
                release.set()
            publish.result(timeout=5)

        self.assert_unpublished(VIDEO_ID)
        self.assertTrue(remaining.samefile(self.media(OTHER_ID)))


class ArtworkTests(unittest.TestCase):
    def test_truncated_http_body_is_not_treated_as_complete(self):
        artwork = importlib.import_module("artwork")
        socket = SimpleNamespace(
            makefile=lambda *_: BytesIO(
                b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nshort"
            )
        )
        response = http.client.HTTPResponse(socket)
        response.begin()
        with patch.object(artwork.http.client, "HTTPSConnection") as connection:
            connection.return_value.getresponse.return_value = response
            self.assertIsNone(
                artwork._download(
                    "https://i.ytimg.com/asset", frozenset({"i.ytimg.com"}), 20
                )
            )

    def test_poster_falls_back_to_smaller_image_when_largest_is_corrupt(self):
        artwork = importlib.import_module("artwork")
        channel_id = "UC" + "A" * 22
        page = json.dumps(
            {
                "metadata": {
                    "channelMetadataRenderer": {
                        "avatar": {
                            "thumbnails": [
                                {"url": "//yt3.ggpht.com/small", "width": 88},
                                {"url": "//yt3.ggpht.com/large", "width": 800},
                            ]
                        }
                    }
                }
            }
        )
        contents = {
            f"https://www.youtube.com/channel/{channel_id}": (
                f"<script>var ytInitialData = {page};</script>".encode()
            ),
            "https://yt3.ggpht.com/large": b"not an image",
            "https://yt3.ggpht.com/small": ARTWORK["poster"],
        }
        with patch.object(
            artwork, "_download", side_effect=lambda url, *_args, **_kw: contents[url]
        ):
            result = artwork.fetch(channel_id, VIDEO_ID, {"poster"})

        with Image.open(BytesIO(result["poster"])) as poster:
            red, green, blue = poster.getpixel((0, 0))
        self.assertGreater(red, max(green, blue))
