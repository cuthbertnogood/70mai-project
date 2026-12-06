"""Disk-aware trip slicing and preflight helpers."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from plan_estimate import ChunkPlan, Trip
from publish_70mai import (
    preflight_free_disk,
    prune_merges_overlapping_window,
)
from trip_slices import (
    chunk_needs_disk_slices,
    plan_disk_slices,
)


class TripSlicePlanTests(unittest.TestCase):
    def test_plan_splits_long_trip_by_disk(self) -> None:
        start = datetime(2026, 11, 9, 9, 0, 0)
        trip = Trip(
            record_type="Normal",
            index=5,
            start=start,
            end=start + timedelta(hours=3),
            clip_count=180,
            duration_sec=3 * 3600.0,
        )
        slices = plan_disk_slices(trip, free_gb=26.0, min_free_gb=5.0)
        self.assertGreater(len(slices), 1)
        total = sum(s.duration_sec for s in slices)
        self.assertAlmostEqual(total, trip.duration_sec, delta=2.0)
        self.assertEqual(slices[0].start, trip.start)
        self.assertEqual(slices[-1].end, trip.end)

    def test_chunk_needs_slices_when_peak_exceeds_free(self) -> None:
        start = datetime(2026, 11, 9, 9, 0, 0)
        trip = Trip(
            record_type="Normal",
            index=5,
            start=start,
            end=start + timedelta(hours=3),
            clip_count=180,
            duration_sec=3 * 3600.0,
        )
        chunk = ChunkPlan(record_type="Normal", index=3, trips=(trip,))
        self.assertTrue(
            chunk_needs_disk_slices(chunk, free_gb=26.0, min_free_gb=5.0)
        )
        self.assertFalse(
            chunk_needs_disk_slices(chunk, free_gb=200.0, min_free_gb=5.0)
        )

    def test_preflight_keeps_uploaded_part(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            video_dir = root / "video"
            temp_dir = root / "tmp"
            (temp_dir / "Normal").mkdir(parents=True)
            uploaded = temp_dir / "Normal" / "part_01.mp4"
            uploaded.write_bytes(b"x" * 1000)
            orphan = temp_dir / "Normal" / "part_99.mp4"
            orphan.write_bytes(b"y" * 500)
            state = {
                "parts": [
                    {
                        "record_type": "Normal",
                        "index": 1,
                        "uploaded": True,
                    }
                ]
            }
            freed = preflight_free_disk(
                video_dir,
                temp_dir,
                record_type="Normal",
                chunk_index=3,
                state=state,
            )
            self.assertTrue(uploaded.is_file())
            self.assertFalse(orphan.is_file())
            self.assertGreaterEqual(freed, 500)

    def test_prune_merges_overlapping_window(self) -> None:
        with TemporaryDirectory() as tmp:
            video_dir = Path(tmp)
            front = video_dir / "Normal" / "Front"
            front.mkdir(parents=True)
            inside = front / "NO_20261109-100000_101000_F.mp4"
            outside = front / "NO_20261109-120000_121000_F.mp4"
            inside.write_bytes(b"a" * 100)
            outside.write_bytes(b"b" * 100)

            class FakeClip:
                def __init__(self, path: Path, start: datetime, end: datetime):
                    self.path = path
                    self.start = start
                    self.end = end

            t0 = datetime(2026, 11, 9, 10, 0, 0)
            clips = [
                FakeClip(inside, t0, t0 + timedelta(minutes=10)),
                FakeClip(outside, t0 + timedelta(hours=2), t0 + timedelta(hours=2, minutes=10)),
            ]

            with mock.patch(
                "compose_70mai.scan_merged_clips",
                return_value=clips,
            ):
                prune_merges_overlapping_window(
                    video_dir,
                    "Normal",
                    datetime(2026, 11, 9, 9, 30, 0),
                    datetime(2026, 11, 9, 10, 30, 0),
                )
            self.assertFalse(inside.is_file())
            self.assertTrue(outside.is_file())


if __name__ == "__main__":
    unittest.main()