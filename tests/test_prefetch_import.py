#!/usr/bin/env python3
"""Import command builder for publish_all_70mai (sync import per chunk)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from plan_estimate import ChunkPlan, Trip  # noqa: E402


def _trip(record_type: str, index: int, hour: int) -> Trip:
    start = datetime(2025, 7, 1, hour, 0, 0)
    end = start.replace(hour=hour, minute=59)
    return Trip(
        record_type=record_type,
        index=index,
        start=start,
        end=end,
        clip_count=6,
        duration_sec=3540.0,
    )


def _chunk(record_type: str, index: int, hour: int) -> ChunkPlan:
    return ChunkPlan(record_type=record_type, index=index, trips=(_trip(record_type, index, hour),))


class BuildImportCmdTests(unittest.TestCase):
    @patch("runtime_config.import_settings", return_value={})
    def test_normal_window_and_status_dir(self, _imp) -> None:
        from publish_all_70mai import build_import_cmd

        chunk = _chunk("Normal", 2, 10)
        cmd = build_import_cmd(
            "python3",
            Path("/Volumes/Untitled"),
            "Normal",
            Path("video/Output"),
            chunk,
            session_gap=120.0,
            state_on_sd=True,
            temp_dir=Path("video/Output/.publish_tmp"),
        )
        self.assertIn("--from", cmd)
        self.assertIn("2025-07-01 10:00:00", cmd)
        self.assertIn("--status-dir", cmd)
        self.assertIn("--state-on-sd", cmd)

    @patch("runtime_config.import_settings", return_value={})
    def test_event_has_no_time_window(self, _imp) -> None:
        from publish_all_70mai import build_import_cmd

        chunk = _chunk("Event", 1, 8)
        cmd = build_import_cmd(
            "python3",
            Path("/Volumes/Untitled"),
            "Event",
            Path("video/Output"),
            chunk,
            session_gap=120.0,
            state_on_sd=False,
            temp_dir=Path("video/Output/.publish_tmp"),
        )
        self.assertNotIn("--from", cmd)
        self.assertIn("--status-dir", cmd)
        self.assertIn("--types", cmd)
        idx = cmd.index("--types")
        self.assertEqual(cmd[idx + 1], "Event")


    def test_no_prefetch_import_flag_in_help(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(LIB / "publish_all_70mai.py"), "--help"],
            capture_output=True,
            text=True,
            env={**__import__("os").environ, "PYTHONPATH": str(LIB)},
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--no-prefetch-import", proc.stdout)
        self.assertIn("параллельно", proc.stdout)
        self.assertIn("upload текущего", proc.stdout)

    def test_next_pending_chunk_skips_done(self) -> None:
        from publish_all_70mai import next_pending_chunk

        chunks = [_chunk("Normal", 1, 10), _chunk("Normal", 2, 12), _chunk("Normal", 3, 14)]
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            with patch("publish_all_70mai.chunk_is_done", side_effect=lambda _s, c: c.index == 2):
                with patch("publish_all_70mai.is_chunk_deferred", return_value=False):
                    nxt = next_pending_chunk(
                        chunks,
                        after_index=1,
                        state={},
                        temp_dir=temp_dir,
                        record_type="Normal",
                    )
            self.assertIsNotNone(nxt)
            self.assertEqual(nxt.index, 3)

    def test_prefetch_handle_runs_runner(self) -> None:
        from publish_all_70mai import PrefetchImportHandle

        chunk = _chunk("Normal", 2, 12)
        handle = PrefetchImportHandle(chunk=chunk, record_type="Normal", during_chunk=1)
        handle.start(lambda: 0)
        self.assertEqual(handle.join(), 0)

    @patch("runtime_config.import_settings", return_value={})
    def test_import_resume_skips_when_merges_ready(self, _imp) -> None:
        from publish_all_70mai import chunk_merges_ready

        with tempfile.TemporaryDirectory() as tmp:
            video_dir = Path(tmp) / "video"
            chunk = _chunk("Normal", 1, 10)
            clip = type("Clip", (), {"path": video_dir / "NO_x_F.mp4"})()
            manifest = type("Man", (), {"clips": [object()]})()
            with patch(
                "compose_70mai.scan_merged_clips",
                side_effect=lambda _vd, cam, **kw: [clip] if cam else [],
            ):
                with patch("clip_timeline.load_manifest", return_value=manifest):
                    # Normal trips are measured by build_aligned_lanes (same as compose).
                    aligned = ([], [], 3540.0, video_dir, video_dir, {})
                    with patch(
                        "compose_2cam_70mai.build_aligned_lanes",
                        return_value=aligned,
                    ):
                        with patch(
                            "clip_timeline.merges_timeline_ready",
                            return_value=(True, ""),
                        ):
                            self.assertTrue(chunk_merges_ready(video_dir, chunk))
                    # Aligned coverage below 98% -> not ready.
                    short = ([], [], 1000.0, video_dir, video_dir, {})
                    with patch(
                        "compose_2cam_70mai.build_aligned_lanes",
                        return_value=short,
                    ):
                        with patch(
                            "clip_timeline.merges_timeline_ready",
                            return_value=(True, ""),
                        ):
                            self.assertFalse(chunk_merges_ready(video_dir, chunk))


if __name__ == "__main__":
    unittest.main()
