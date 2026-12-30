import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import youtube

CHANNEL_SUFFIX = "A" * 22
CHANNEL_ID = "UC" + CHANNEL_SUFFIX
OTHER_SUFFIX = "B" * 22
VIDEO_ID = "sample00001"


def rss(root_channel=CHANNEL_SUFFIX, entry_channel=CHANNEL_ID):
    return BytesIO(
        f"""\
<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
  <id>yt:channel:{root_channel}</id>
  <yt:channelId>{root_channel}</yt:channelId>
  <title>Sample channel</title>
  <entry>
    <id>yt:video:{VIDEO_ID}</id>
    <yt:videoId>{VIDEO_ID}</yt:videoId>
    <yt:channelId>{entry_channel}</yt:channelId>
    <title>Sample &amp; demo</title>
    <published>2024-01-01T00:00:00+00:00</published>
  </entry>
</feed>
""".encode()
    )


class YouTubeTests(unittest.TestCase):
    def test_feed_accepts_unprefixed_root_id_and_full_entry_channel_id(self):
        with patch.object(youtube._FEED_OPENER, "open", return_value=rss()):
            uploads = youtube.feed(CHANNEL_ID)
        self.assertEqual(uploads, [(VIDEO_ID, "Sample & demo", 1_704_067_200)])

    def test_feed_rejects_a_foreign_channel_at_the_root_or_in_an_entry(self):
        for foreign in (
            {"root_channel": OTHER_SUFFIX},
            {"entry_channel": "UC" + OTHER_SUFFIX},
        ):
            with (
                self.subTest(**foreign),
                patch.object(youtube._FEED_OPENER, "open", return_value=rss(**foreign)),
                self.assertRaises(youtube.YouTubeError),
            ):
                youtube.feed(CHANNEL_ID)

    def test_download_reports_explicit_size_rejection_even_when_extractor_exits_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = SimpleNamespace(
                communicate=lambda *, timeout: (
                    (
                        b"\r[download] File is larger than max-filesize "
                        b"(536870913 bytes > 536870912 bytes). Aborting.\n"
                    ),
                    b"",
                ),
                returncode=0,
            )
            with (
                patch.object(youtube.db, "DATA_DIR", Path(directory)),
                patch.object(youtube.subprocess, "Popen", return_value=proc),
                self.assertRaisesRegex(
                    youtube.YouTubeError, "exceeds the download size limit"
                ),
            ):
                youtube.download(VIDEO_ID, Path(directory) / f"{VIDEO_ID}.mp4")

    def test_download_does_not_accept_an_oversized_final_mp4(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / f"{VIDEO_ID}.mp4"
            path.write_bytes(b"x" * 33)
            with (
                patch.object(youtube, "MAX_STREAM_BYTES", 16),
                patch.object(youtube, "_run", return_value=b""),
                self.assertRaisesRegex(
                    youtube.YouTubeError, "exceeds the combined download size limit"
                ),
            ):
                youtube.download(VIDEO_ID, path)

    def test_disk_quota_failure_from_extractor_is_a_disk_deferral(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = SimpleNamespace(
                communicate=lambda *, timeout: (
                    b"",
                    b"ERROR: file write failed: [Errno 122] Disk quota exceeded\n",
                ),
                returncode=1,
            )
            with (
                patch.object(youtube.db, "DATA_DIR", Path(directory)),
                patch.object(youtube.subprocess, "Popen", return_value=proc),
                self.assertRaises(youtube.DiskFull),
            ):
                youtube.download(VIDEO_ID, Path(directory) / f"{VIDEO_ID}.mp4")

    def test_resolve_rejects_non_youtube_sources_without_running_extractor(self):
        with patch.object(
            youtube, "_run", side_effect=AssertionError("unexpected extractor call")
        ) as run:
            for source in (
                "https://example.com/@sample",
                "https://youtube.com.example.com/@sample",
                "https://youtube.com@example.com/@sample",
                "file:///sample",
            ):
                with self.subTest(source=source), self.assertRaises(ValueError):
                    youtube.resolve(source)
            run.assert_not_called()
