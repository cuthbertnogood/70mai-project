import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import youtube_metadata as ym
import youtube_upload


class YouTubeMetadataFormatTests(unittest.TestCase):
    def test_record_type_ru(self) -> None:
        self.assertEqual(ym.record_type_label("Normal"), "простые записи")
        self.assertEqual(ym.record_type_label("Event"), "запись события")
        self.assertEqual(ym.record_type_label("Parking"), "запись парковки")

    def test_build_youtube_title_same_day(self) -> None:
        start = datetime(2025, 8, 10, 8, 50, 33)
        end = start + timedelta(minutes=30)
        title = ym.build_youtube_title("70mai 2025-08-10", "Parking", [(start, end)])
        self.assertIn("запись парковки", title)
        self.assertIn("10.08.2025 08:50", title)
        self.assertIn("09:20", title)

    def test_build_youtube_title_cross_day(self) -> None:
        start = datetime(2025, 8, 10, 8, 50)
        end = datetime(2025, 9, 3, 9, 47)
        title = ym.build_youtube_title("70mai", "Parking", [(start, end)])
        self.assertIn("03.09.2025 09:47", title)

    def test_build_youtube_title_truncates_to_100(self) -> None:
        start = datetime(2025, 1, 1, 0, 0)
        end = datetime(2026, 12, 31, 23, 59)
        title = ym.build_youtube_title("70mai very long base title prefix", "Normal", [(start, end)])
        self.assertLessEqual(len(title), ym.TITLE_MAX_LEN)

    def test_merge_contiguous_ranges_collapses_abutting(self) -> None:
        t0 = datetime(2025, 7, 15, 18, 11, 57)
        ranges = [
            (t0 + timedelta(minutes=i), t0 + timedelta(minutes=i + 1))
            for i in range(5)
        ]
        # Gap after clip 5 (>2s), then two more abutting clips.
        gap_start = ranges[-1][1] + timedelta(seconds=27)
        ranges.extend(
            [
                (gap_start, gap_start + timedelta(minutes=1)),
                (gap_start + timedelta(minutes=1), gap_start + timedelta(minutes=2)),
            ]
        )
        spans = ym.merge_contiguous_ranges(ranges)
        self.assertEqual(len(spans), 2)
        self.assertEqual(spans[0], (t0, t0 + timedelta(minutes=5)))
        self.assertEqual(
            spans[1],
            (gap_start, gap_start + timedelta(minutes=2)),
        )

    def test_merge_spans_video_offsets_wall_vs_slot(self) -> None:
        a0 = datetime(2025, 7, 15, 18, 11, 57)
        a1 = datetime(2025, 7, 15, 18, 40, 24)
        b0 = datetime(2026, 11, 9, 4, 31, 46)
        b1 = datetime(2026, 11, 9, 5, 6, 44)
        c0 = datetime(2026, 11, 9, 5, 7, 11)
        c1 = datetime(2026, 11, 9, 5, 29, 11)
        wall = ym.merge_contiguous_spans(
            [(a0, a1), (b0, b1), (c0, c1)], mode="wall"
        )
        self.assertEqual(len(wall), 3)
        self.assertEqual(wall[0][2], 0.0)
        # Large July→Nov hole is a trip boundary (not in video).
        self.assertEqual(wall[1][2], (a1 - a0).total_seconds())
        # 27s hole inside Nov session is black-filled in wall mode.
        self.assertEqual(
            wall[2][2],
            (a1 - a0).total_seconds() + (c0 - b0).total_seconds(),
        )
        slot = ym.merge_contiguous_spans(
            [(a0, a1), (b0, b1), (c0, c1)], mode="slot"
        )
        self.assertEqual(
            slot[2][2],
            (a1 - a0).total_seconds() + (b1 - b0).total_seconds(),
        )

    def test_build_youtube_body_lists_continuous_spans(self) -> None:
        start = datetime(2025, 8, 10, 9, 59, 47)
        mid = start + timedelta(seconds=30)
        end = mid + timedelta(seconds=30)
        body = ym.build_youtube_body("Parking", [(start, mid), (mid, end)])
        self.assertIn("Тип: запись парковки", body)
        self.assertNotIn("Клип", body)
        self.assertIn("0:00  10.08.2025 09:59:47 — 10.08.2025 10:00:47", body)
        self.assertEqual(body.count(" — "), 1)

    def test_build_youtube_body_links_with_video_id(self) -> None:
        a0 = datetime(2025, 7, 15, 18, 11, 57)
        a1 = datetime(2025, 7, 15, 18, 40, 24)
        b0 = datetime(2026, 11, 9, 4, 31, 46)
        b1 = datetime(2026, 11, 9, 5, 6, 44)
        body = ym.build_youtube_body(
            "Normal",
            [(a0, a1), (b0, b1)],
            video_id="hi8I4bIZRUQ",
        )
        self.assertIn("https://youtu.be/hi8I4bIZRUQ?t=0  ", body)
        offset = int((a1 - a0).total_seconds())
        self.assertIn(f"https://youtu.be/hi8I4bIZRUQ?t={offset}  ", body)
        self.assertIn("15.07.2025 18:11:57 — 15.07.2025 18:40:24", body)

    def test_build_youtube_body_splits_on_gap(self) -> None:
        a0 = datetime(2025, 7, 15, 18, 11, 57)
        a1 = datetime(2025, 7, 15, 18, 40, 24)
        b0 = datetime(2026, 11, 9, 4, 31, 46)
        b1 = datetime(2026, 11, 9, 5, 6, 44)
        c0 = datetime(2026, 11, 9, 5, 7, 11)
        c1 = datetime(2026, 11, 9, 5, 29, 11)
        body = ym.build_youtube_body(
            "Parking",
            [(a0, a1), (b0, b1), (c0, c1)],
        )
        self.assertIn("15.07.2025 18:11:57 — 15.07.2025 18:40:24", body)
        self.assertIn("09.11.2026 04:31:46 — 09.11.2026 05:06:44", body)
        self.assertIn("09.11.2026 05:07:11 — 09.11.2026 05:29:11", body)
        self.assertIn("0:00  ", body)

    def test_build_youtube_body_truncates_long_list(self) -> None:
        # Force many non-contiguous spans so truncation still kicks in.
        ranges = []
        t0 = datetime(2025, 1, 1, 0, 0, 0)
        for i in range(80):
            start = t0 + timedelta(minutes=i * 10)
            ranges.append((start, start + timedelta(seconds=30)))
        body = ym.build_youtube_body("Event", ranges, max_len=800)
        self.assertIn("… и ещё", body)
        self.assertIn("диапазонов", body)
        self.assertLessEqual(len(body), 800)


class YouTubeMetadataCollectTests(unittest.TestCase):
    def test_collect_from_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video_dir = root / "Output"
            merge_dir = video_dir / "Parking" / "Front"
            merge_dir.mkdir(parents=True)
            merge = merge_dir / "PA_20250810-095947_100017_F.mp4"
            merge.write_bytes(b"x")
            wall = datetime(2025, 8, 10, 9, 59, 47)
            manifest = {
                "version": 1,
                "record_type": "Parking",
                "camera": "Front",
                "merge": merge.name,
                "clips": [
                    {
                        "key": "20250810095947-000001",
                        "wall": wall.isoformat(),
                        "dur": 30.0,
                        "offset": 0.0,
                        "src": "PA20250810095947-000001F.MP4",
                    }
                ],
            }
            merge.with_name(merge.name + ".timeline.json").write_text(
                __import__("json").dumps(manifest),
                encoding="utf-8",
            )
            ranges = ym.collect_clip_ranges(video_dir, "Parking")
            self.assertEqual(len(ranges), 1)
            self.assertEqual(ranges[0][0], wall)
            self.assertEqual(ranges[0][1], wall + timedelta(seconds=30))


class YouTubeUpdateApiTests(unittest.TestCase):
    def test_update_video_metadata(self) -> None:
        youtube = MagicMock()
        youtube.videos().list().execute.return_value = {
            "items": [{"snippet": {"title": "old", "description": "d", "categoryId": "22"}}]
        }
        with patch.object(youtube_upload, "get_youtube_service", return_value=youtube):
            youtube_upload.update_video_metadata(
                "abc123",
                title="new title",
                description="new body",
            )
        youtube.videos().update.assert_called_once()

    def test_post_video_comment(self) -> None:
        youtube = MagicMock()
        youtube.commentThreads().insert().execute.return_value = {"id": "thread1"}
        with patch.object(youtube_upload, "get_youtube_service", return_value=youtube):
            with patch.object(
                youtube_upload,
                "fetch_youtube_channel_id",
                return_value="UC_test",
            ):
                thread_id = youtube_upload.post_video_comment("abc123", "hello")
        self.assertEqual(thread_id, "thread1")
        insert_call = youtube.commentThreads().insert.call_args
        body = insert_call.kwargs.get("body") or insert_call[1].get("body")
        self.assertEqual(body["snippet"]["channelId"], "UC_test")
        self.assertEqual(body["snippet"]["videoId"], "abc123")


if __name__ == "__main__":
    unittest.main()
