"""Corrupt / incomplete merges must be dropped, not crash repair."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from compose_70mai import discard_corrupt_merge, scan_merged_clips


class CorruptMergePurgeTests(unittest.TestCase):
    def test_discard_removes_merge_and_sidecars(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "NO_20261109-105923_110818_F.mp4"
            path.write_bytes(b"not-a-real-mp4")
            path.with_name(path.name + ".timeline.json").write_text("{}")
            path.with_name(path.name + ".partial").write_bytes(b"partial")
            discard_corrupt_merge(path, "test")
            self.assertFalse(path.exists())
            self.assertFalse(path.with_name(path.name + ".timeline.json").exists())
            self.assertFalse(path.with_name(path.name + ".partial").exists())

    def test_scan_deletes_unreadable_and_keeps_good(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            front = root / "Normal" / "Front"
            front.mkdir(parents=True)
            bad = front / "NO_20261109-105923_110818_F.mp4"
            good = front / "NO_20261109-104923_105823_F.mp4"
            bad.write_bytes(b"broken")
            good.write_bytes(b"ok-enough-for-parse")

            def fake_probe(path: Path) -> float:
                if path == bad:
                    raise OSError("moov atom not found")
                return 600.0

            with mock.patch("compose_70mai.probe_duration", side_effect=fake_probe):
                clips = scan_merged_clips(root, "Front", record_type="Normal", probe=True)

            self.assertFalse(bad.exists())
            self.assertTrue(good.exists())
            self.assertEqual([c.path.name for c in clips], [good.name])
            self.assertEqual(clips[0].duration, 600.0)


if __name__ == "__main__":
    unittest.main()
