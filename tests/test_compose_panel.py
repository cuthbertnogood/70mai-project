#!/usr/bin/env python3
"""Compose detail panel for the web Dashboard."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta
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
            base = Path(tmp)
            root = base / ".publish_tmp"
            root.mkdir()
            video = base / "video" / "Output"
            front = video / "Normal" / "Front"
            back = video / "Normal" / "Back"
            front.mkdir(parents=True)
            back.mkdir(parents=True)
            trip_start = datetime(2026, 8, 14, 10, 0, 0)
            trip_end = trip_start + timedelta(hours=2)
            # Encode @ 46m → cursor 10:46 → middle pair is «сейчас encode».
            (front / "NO_20260814-100000_101000_F.mp4").write_bytes(b"f" * 2048)
            (back / "NO_20260814-100000_101000_B.mp4").write_bytes(b"b" * 2048)
            (front / "NO_20260814-104000_105000_F.mp4").write_bytes(b"f" * 2048)
            (back / "NO_20260814-104000_105000_B.mp4").write_bytes(b"b" * 2048)
            (front / "NO_20260814-110000_111000_F.mp4").write_bytes(b"f" * 2048)
            (back / "NO_20260814-110000_111000_B.mp4").write_bytes(b"b" * 2048)
            # Outside trip window — must not appear as compose source.
            (front / "NO_20260814-130000_131000_F.mp4").write_bytes(b"z" * 512)
            trip_dir = root / "Normal" / "chunk_01"
            trip_dir.mkdir(parents=True)
            (trip_dir / "trip_01.mp4").write_bytes(b"x" * 4096)
            # Sibling trip in the same roll — compose panel must not list it
            # as a second «итог» while encoding trip_01.
            (trip_dir / "trip_02.mp4").write_bytes(b"y" * 2048)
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
                "record_type": "Normal",
                "chunk_index": 1,
                "trip_index": 1,
                "percent": 38.0,
                "speed": 1.94,
                "speed_unit": "x",
                "eta": "38m 46s",
                "elapsed": "23m 58s",
                "output_bytes": 850 * 1024 * 1024,
            }
            rows = [
                {
                    "record_type": "Normal",
                    "chunk_index": 1,
                    "chunk_display_index": 1,
                    "chunk_total": 2,
                    "status": "compose",
                    "trip_index": 1,
                    "trip_start": trip_start,
                    "trip_end": trip_end,
                }
            ]
            procs = [
                PipelineProc(42, 600, "ffmpeg", "ffmpeg encode trip_01.mp4"),
            ]
            panel = build_compose_panel(
                temp_dir=root,
                live=live,
                processes=procs,
                rows=rows,
                types=["Normal"],
                video_dir=video,
            )
            self.assertTrue(panel["active"])
            self.assertIn("р1/2", panel["title"])
            self.assertIn("Normal", panel["title"])
            self.assertIn("trip_01", panel["title"])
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
            self.assertEqual(fm["outputs"]["files"], 1)
            out_blocks = fm["outputs"]["groups"][0]["blocks"]
            self.assertEqual(len(out_blocks), 1)
            out_block = out_blocks[0]
            self.assertEqual(out_block["n"], "trip_01.mp4")
            self.assertTrue(out_block["active"])
            self.assertEqual(out_block["proc"], "compose")
            self.assertEqual(fm["sources"]["files"], 6)
            by_name = {
                b["n"]: b
                for g in fm["sources"]["groups"]
                for b in g["blocks"]
            }
            self.assertEqual(
                set(by_name),
                {
                    "NO_20260814-100000_101000_F.mp4",
                    "NO_20260814-100000_101000_B.mp4",
                    "NO_20260814-104000_105000_F.mp4",
                    "NO_20260814-104000_105000_B.mp4",
                    "NO_20260814-110000_111000_F.mp4",
                    "NO_20260814-110000_111000_B.mp4",
                },
            )
            self.assertEqual(by_name["NO_20260814-100000_101000_F.mp4"]["work"], "done")
            self.assertEqual(by_name["NO_20260814-104000_105000_F.mp4"]["work"], "encoding")
            self.assertEqual(by_name["NO_20260814-104000_105000_B.mp4"]["work"], "encoding")
            self.assertTrue(by_name["NO_20260814-104000_105000_F.mp4"]["active"])
            self.assertEqual(by_name["NO_20260814-110000_111000_F.mp4"]["work"], "queued")
            self.assertEqual(
                set(fm["sources"]["current"]),
                {
                    "NO_20260814-104000_105000_F.mp4",
                    "NO_20260814-104000_105000_B.mp4",
                },
            )
            self.assertAlmostEqual(fm["sources"]["cursor_sec"] or 0, 46 * 60 + 7, delta=1)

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
