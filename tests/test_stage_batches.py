"""Independent stage→part ranges (no growing re-concat)."""

from __future__ import annotations

import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from import_70mai import (
    Clip,
    DiskSpaceReserveError,
    _is_enospc,
    plan_stage_batches,
    stage_clips_locally,
)


class StageBatchPlanTests(unittest.TestCase):
    def test_empty(self) -> None:
        self.assertEqual(plan_stage_batches(0, 10), [])

    def test_single_batch(self) -> None:
        self.assertEqual(plan_stage_batches(7, 10), [(0, 7)])

    def test_exact_batches(self) -> None:
        self.assertEqual(
            plan_stage_batches(20, 10),
            [(0, 10), (10, 20)],
        )

    def test_tail_batch(self) -> None:
        self.assertEqual(
            plan_stage_batches(248, 10),
            [(i, min(i + 10, 248)) for i in range(0, 248, 10)],
        )
        ranges = plan_stage_batches(248, 10)
        self.assertEqual(len(ranges), 25)
        self.assertEqual(ranges[-1], (240, 248))
        # Parts are independent index ranges — never overlapping / nested.
        covered = 0
        prev_end = 0
        for start, end in ranges:
            self.assertEqual(start, prev_end)
            self.assertGreater(end, start)
            covered += end - start
            prev_end = end
        self.assertEqual(covered, 248)

    def test_stage_aborts_before_copy_when_reserve_would_be_breached(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "NO20261206-100000-000001F.MP4"
            source.write_bytes(b"video")
            clip = Clip(
                path=source,
                record_type="Normal",
                camera="Front",
                timestamp=datetime(2026, 12, 6, 10),
                sequence=1,
                duration=60.0,
            )
            with (
                patch("import_70mai.clip_unreadable_reason", return_value=None),
                patch("import_70mai._staged_matches_source", return_value=False),
                patch(
                    "import_70mai.shutil.disk_usage",
                    return_value=SimpleNamespace(free=1024**3),
                ),
                patch("import_70mai.shutil.copyfile") as copyfile,
            ):
                with self.assertRaisesRegex(DiskSpaceReserveError, "disk reserve guard"):
                    stage_clips_locally(
                        [clip], root / "stage", min_free_gb=2.0
                    )
            copyfile.assert_not_called()

    def test_stage_aborts_on_enospc_during_copy(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "NO20261206-100000-000001F.MP4"
            source.write_bytes(b"video")
            clip = Clip(
                path=source,
                record_type="Normal",
                camera="Front",
                timestamp=datetime(2026, 12, 6, 10),
                sequence=1,
                duration=60.0,
            )
            with (
                patch("import_70mai.clip_unreadable_reason", return_value=None),
                patch("import_70mai._staged_matches_source", return_value=False),
                patch(
                    "import_70mai.shutil.disk_usage",
                    return_value=SimpleNamespace(free=100 * 1024**3),
                ),
                patch(
                    "import_70mai.shutil.copyfile",
                    side_effect=OSError(28, "No space left on device"),
                ) as copyfile,
            ):
                with self.assertRaisesRegex(DiskSpaceReserveError, "disk full during copy"):
                    stage_clips_locally(
                        [clip], root / "stage", min_free_gb=2.0
                    )
            self.assertEqual(copyfile.call_count, 1)

    def test_is_enospc(self) -> None:
        self.assertTrue(_is_enospc(OSError(28, "No space left on device")))
        self.assertFalse(_is_enospc(OSError(13, "Permission denied")))

    def test_batch_size_floor(self) -> None:
        self.assertEqual(plan_stage_batches(3, 0), [(0, 1), (1, 2), (2, 3)])


if __name__ == "__main__":
    unittest.main()
