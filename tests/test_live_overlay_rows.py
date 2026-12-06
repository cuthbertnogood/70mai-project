"""Per-trip live overlay: only the active trip shows compose/upload."""

from __future__ import annotations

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

from autopilot_dashboard import (  # noqa: E402
    TripRow,
    _row_is_live_overlay,
    _stage_label,
    _status_active_key,
)


def _row(trip_index: int, *, status: str = "pending") -> TripRow:
    return TripRow(
        key=f"Normal:1:{trip_index}",
        record_type="Normal",
        chunk_index=1,
        trip_index=trip_index,
        label=f"trip {trip_index}",
        duration_sec=7200.0,
        status=status,
    )


class LiveOverlayRowsTests(unittest.TestCase):
    def test_only_active_trip_gets_live_overlay(self) -> None:
        rows = [_row(1), _row(2), _row(3)]
        st = {
            "record_type": "Normal",
            "chunk_index": 1,
            "trip_index": 2,
            "phase": "compose",
            "percent": 63.0,
        }
        active = _status_active_key(rows, st)
        self.assertEqual(active, "Normal:1:2")
        self.assertFalse(_row_is_live_overlay(rows[0], st, active))
        self.assertTrue(_row_is_live_overlay(rows[1], st, active))
        self.assertFalse(_row_is_live_overlay(rows[2], st, active))

    def test_stage_labels(self) -> None:
        self.assertEqual(_stage_label("compose", percent=63.0), "сборка F+B 63%")
        self.assertEqual(_stage_label("composed"), "собрано")
        self.assertEqual(_stage_label("pending"), "ожидание")

    def test_refresh_marks_siblings_composed(self) -> None:
        from autopilot_dashboard import Dashboard

        st = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "record_type": "Normal",
            "chunk_index": 1,
            "trip_index": 2,
            "phase": "compose",
            "percent": 63.0,
            "detail": "63%",
            "stalled": False,
            "reason": "",
        }
        with tempfile.TemporaryDirectory() as td:
            temp = Path(td)
            video = temp / "video"
            video.mkdir()
            chunk = temp / "Normal" / "chunk_01"
            chunk.mkdir(parents=True)
            (chunk / "trip_01.mp4").write_bytes(b"x" * 1_000_000)
            rows = [_row(1), _row(2), _row(3)]
            dash = Dashboard(
                rows=rows,
                plan_chunks=[],
                video_dir=video,
                temp_dir=temp,
                source=None,
                types=["Normal"],
                check_disk=video,
                enabled=False,
            )
            with patch(
                "autopilot_dashboard.resolve_live_status", return_value=st
            ), patch(
                "autopilot_dashboard._status_is_stale", return_value=False
            ):
                dash._refresh_from_status()
            self.assertEqual(rows[0].status, "composed")
            self.assertEqual(rows[0].progress, "собрано")
            self.assertEqual(rows[1].status, "compose")
            self.assertEqual(rows[1].progress, "сборка F+B 63%")
            self.assertEqual(rows[2].status, "pending")
            self.assertEqual(rows[2].progress, "ожидание")


if __name__ == "__main__":
    unittest.main()
