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
    wait_for_disk_reserve,
)


def _clip(root: Path, name: str = "NO20261206-100000-000001F.MP4") -> Clip:
    source = root / name
    source.write_bytes(b"video")
    return Clip(
        path=source,
        record_type="Normal",
        camera="Front",
        timestamp=datetime(2026, 12, 6, 10),
        sequence=1,
        duration=60.0,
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
        covered = 0
        prev_end = 0
        for start, end in ranges:
            self.assertEqual(start, prev_end)
            self.assertGreater(end, start)
            covered += end - start
            prev_end = end
        self.assertEqual(covered, 248)

    def test_stage_aborts_immediately_when_wait_disabled(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip = _clip(root)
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
                        [clip],
                        root / "stage",
                        min_free_gb=2.0,
                        wait_disk=False,
                    )
            copyfile.assert_not_called()

    def test_wait_for_disk_reserve_recovers(self) -> None:
        frees = [
            SimpleNamespace(free=1024**3),
            SimpleNamespace(free=50 * 1024**3),
        ]

        def _usage(_path: Path) -> SimpleNamespace:
            return frees.pop(0) if frees else SimpleNamespace(free=50 * 1024**3)

        with (
            patch("import_70mai.shutil.disk_usage", side_effect=_usage),
            patch("import_70mai.time.sleep") as sleep,
        ):
            wait_for_disk_reserve(
                Path("."),
                copy_bytes=1024,
                min_free_gb=2.0,
                max_attempts=3,
                retry_sec=1.0,
            )
        sleep.assert_called_once_with(1.0)

    def test_stage_waits_then_copies_when_space_recovers(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip = _clip(root)
            frees = [
                SimpleNamespace(free=1024**3),
                SimpleNamespace(free=100 * 1024**3),
            ]

            def _usage(_path: Path) -> SimpleNamespace:
                return frees.pop(0) if frees else SimpleNamespace(free=100 * 1024**3)

            with (
                patch("import_70mai.clip_unreadable_reason", return_value=None),
                patch(
                    "import_70mai._staged_matches_source",
                    side_effect=[False, True],
                ),
                patch("import_70mai.shutil.disk_usage", side_effect=_usage),
                patch(
                    "import_70mai.shutil.copyfile",
                    side_effect=lambda src, dst: Path(dst).write_bytes(b"video"),
                ) as copyfile,
                patch("import_70mai.DISK_RESERVE_WAIT_ATTEMPTS", 3),
                patch("import_70mai.DISK_RESERVE_WAIT_SEC", 0.0),
                patch("import_70mai.time.sleep"),
            ):
                staged = stage_clips_locally(
                    [clip], root / "stage", min_free_gb=2.0
                )
            self.assertEqual(len(staged), 1)
            copyfile.assert_called()
            self.assertEqual(len(frees), 0)


    def test_stage_retries_after_enospc_when_space_returns(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip = _clip(root)
            calls = {"n": 0}

            def _copyfile(src: Path, dst: Path) -> None:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise OSError(28, "No space left on device")
                Path(dst).write_bytes(b"video")

            with (
                patch("import_70mai.clip_unreadable_reason", return_value=None),
                patch(
                    "import_70mai._staged_matches_source",
                    side_effect=[False, True],
                ),
                patch(
                    "import_70mai.shutil.disk_usage",
                    return_value=SimpleNamespace(free=100 * 1024**3),
                ),
                patch("import_70mai.shutil.copyfile", side_effect=_copyfile),
                patch("import_70mai.time.sleep"),
            ):
                staged = stage_clips_locally(
                    [clip], root / "stage", min_free_gb=2.0
                )
            self.assertEqual(len(staged), 1)
            self.assertEqual(calls["n"], 2)

    def test_is_enospc(self) -> None:
        self.assertTrue(_is_enospc(OSError(28, "No space left on device")))
        self.assertFalse(_is_enospc(OSError(13, "Permission denied")))

    def test_batch_size_floor(self) -> None:
        self.assertEqual(plan_stage_batches(3, 0), [(0, 1), (1, 2), (2, 3)])


if __name__ == "__main__":
    unittest.main()
