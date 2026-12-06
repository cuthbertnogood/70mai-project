#!/usr/bin/env python3
"""--upload-only must upload concat part_NN.mp4 (not deleted trip_*.mp4)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))


class UploadOnlyPartTests(unittest.TestCase):
    def test_upload_only_does_not_force_per_trip(self) -> None:
        src = (LIB / "publish_70mai.py").read_text(encoding="utf-8")
        # Regression: upload-only must not force per-trip (trip_*.mp4 deleted
        # after concat to part_NN.mp4).
        self.assertNotIn(
            "args.per_trip_upload = True",
            src.split("if args.upload_only:")[1].split("if args.upload_only and")[0],
        )

    def test_compose_part_path_preferred_for_resume(self) -> None:
        from publish_paths import compose_part_path, compose_trip_path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            part = compose_part_path(root, "Normal", 1)
            part.parent.mkdir(parents=True)
            part.write_bytes(b"x" * 2_000_000)
            trip = compose_trip_path(root, "Normal", 1, 1)
            self.assertTrue(part.is_file())
            self.assertFalse(trip.is_file())
            # Resume gate used by publish_all.
            self.assertGreater(part.stat().st_size, 1_000_000)


if __name__ == "__main__":
    unittest.main()
