#!/usr/bin/env python3
"""Compose detail panel for the web Dashboard."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from autopilot_dashboard import (  # noqa: E402
    PipelineProc,
    build_compose_panel,
    parse_compose_meta_from_log,
)


class ComposePanelTests(unittest.TestCase):
    def test_parse_compose_meta_from_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            (root / "publish_all.log").write_text(
                f"{now} Aligned timeline compose (Front/Back slot-synced)\n"
                f"{now} Duration:      7309 sec (2h 01m 49s)\n"
                f"{now} Slots:         42 (missing front=1, back=0, "
                f"max pair spread=0.40s)\n"
                f"{now} Black fill:    front=12.5s (max 8.0s), "
                f"back=0.0s (max 0.0s)\n"
                f"{now} Window clips:  front 40/44, back 42/42 "
                f"(outside trip window skipped)\n"
                f"{now} Attempt: hw encode only\n"
                f"{now}   [sync] output duration OK: 7309.0s (target 7309.0s)\n",
                encoding="utf-8",
            )
            meta = parse_compose_meta_from_log(root)
            self.assertEqual(meta["mode"], "aligned Front↑+Back↓")
            self.assertIn("42 слотов", meta["slots"])
            self.assertIn("front 12.5s", meta["black_fill"])
            self.assertIn("front 40/44", meta["window_clips"])
            self.assertEqual(meta["attempt"], "hw encode only")
            self.assertIn("OK", meta["sync"])

    def test_build_compose_panel_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".publish_tmp"
            root.mkdir()
            trip_dir = root / "Parking" / "chunk_01"
            trip_dir.mkdir(parents=True)
            (trip_dir / "trip_02.mp4").write_bytes(b"x" * 4096)
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            (root / "publish_all.log").write_text(
                f"{now} Encode: [████████░░░░░░░░░░░░░░░░░░░░░░░░░░░░] "
                f"46m 07s/2h 01m 19s (38.0%) | 23m 58s elapsed | ETA 38m 46s "
                f"| speed 1.94x\n"
                f"{now} Aligned timeline compose (Front/Back slot-synced)\n"
                f"{now} Slots:         10 (missing front=0, back=1, "
                f"max pair spread=1.20s)\n"
                f"{now} Attempt: software encode\n",
                encoding="utf-8",
            )
            live = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "phase": "compose",
                "record_type": "Parking",
                "chunk_index": 1,
                "trip_index": 2,
                "percent": 38.0,
                "speed": 1.94,
                "speed_unit": "x",
                "eta": "38m 46s",
                "elapsed": "23m 58s",
                "output_bytes": 850 * 1024 * 1024,
            }
            rows = [
                {
                    "record_type": "Parking",
                    "chunk_index": 1,
                    "chunk_display_index": 3,
                    "chunk_total": 5,
                    "status": "compose",
                    "trip_index": 2,
                }
            ]
            procs = [
                PipelineProc(42, 600, "ffmpeg", "ffmpeg encode trip_02.mp4"),
            ]
            panel = build_compose_panel(
                temp_dir=root,
                live=live,
                processes=procs,
                rows=rows,
                types=["Parking"],
            )
            self.assertTrue(panel["active"])
            self.assertIn("р3/5", panel["title"])
            self.assertIn("Parking", panel["title"])
            self.assertIn("trip_02", panel["title"])
            self.assertAlmostEqual(panel["percent"], 38.0)
            self.assertEqual(panel["speed"], "1.94x")
            self.assertEqual(panel["eta"], "38m 46s")
            self.assertEqual(panel["output_size"], "850 MB")
            keys = {r["k"] for r in panel["rows"]}
            self.assertIn("Прогресс", keys)
            self.assertIn("Слоты", keys)
            self.assertIn("Попытка", keys)
            self.assertIn("Процесс", keys)
            self.assertEqual(panel["process"]["pid"], 42)
            fm = panel["filemap"]
            self.assertEqual(fm["files"], 1)
            self.assertEqual(len(fm["groups"]), 1)
            block = fm["groups"][0]["blocks"][0]
            self.assertEqual(block["n"], "trip_02.mp4")
            self.assertTrue(block["active"])
            self.assertEqual(block["proc"], "compose")

    def test_build_compose_panel_idle(self) -> None:
        panel = build_compose_panel(
            temp_dir=None,
            live={"phase": "upload", "percent": 10},
            processes=[],
            rows=[],
        )
        self.assertFalse(panel["active"])
        self.assertEqual(panel["rows"], [])
        self.assertEqual(panel["filemap"]["files"], 0)


if __name__ == "__main__":
    unittest.main()
