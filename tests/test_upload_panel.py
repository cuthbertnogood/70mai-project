#!/usr/bin/env python3
"""YouTube upload detail panel for the web Dashboard."""

from __future__ import annotations

import json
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
    build_upload_panel,
    parse_upload_meta_from_log,
)


class UploadPanelTests(unittest.TestCase):
    def test_parse_upload_meta_from_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            (root / "publish_all.log").write_text(
                f"{now}   YouTube: 70mai Parking 2026-08-14 "
                f"(12 clip(s) in description/comment)\n"
                f"{now} Uploading: trip_01.mp4 (1.20 GB) — "
                f"70mai Parking 2026-08-14\n"
                f"{now}   QUOTA NOTE: 2 upload(s) pending, "
                f"4 of ~6 daily slot(s) left (Pacific). OK to proceed.\n"
                f"{now}   Uploaded: https://youtu.be/abc123XYZ01 "
                f"(1.20 GB, 8m 12s)\n",
                encoding="utf-8",
            )
            (root / "youtube_upload.diag.jsonl").write_text(
                json.dumps(
                    {
                        "event": "upload_start",
                        "title": "70mai Parking 2026-08-14",
                        "resume": True,
                        "chunk_bytes": 256 * 1024 * 1024,
                        "size_bytes": 1_288_490_188,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            meta = parse_upload_meta_from_log(root)
            self.assertIn("Parking", meta["title"])
            self.assertEqual(meta["clips"], "12 clip(s)")
            self.assertEqual(meta["file"], "trip_01.mp4")
            self.assertIn("1.20", meta["file_size"])
            self.assertEqual(meta["youtube_url"], "https://youtu.be/abc123XYZ01")
            self.assertIn("pending", meta["quota"])
            self.assertIn("resume", meta["resume"].lower())
            self.assertEqual(meta["chunk"], "256 MB")

    def test_build_upload_panel_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / ".publish_tmp"
            trip_dir = root / "Normal" / "chunk_01"
            trip_dir.mkdir(parents=True)
            (trip_dir / "trip_01.mp4").write_bytes(b"x" * 4096)
            (trip_dir / "trip_02.mp4").write_bytes(b"y" * 2048)
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            (root / "publish_all.log").write_text(
                f"{now}   YouTube: 70mai Normal trip_01 "
                f"(8 clip(s) in description/comment)\n"
                f"{now}   Upload trip_01.mp4: [##------] "
                f"100.0 MB/1.2 GB (8%) | 2.5 MB/s | 40s elapsed | ETA 7m\n",
                encoding="utf-8",
            )
            live = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "phase": "upload",
                "record_type": "Normal",
                "chunk_index": 1,
                "trip_index": 1,
                "percent": 8.0,
                "speed": 2.5,
                "speed_unit": "MB/s",
                "eta": "7m",
                "elapsed": "40s",
                "detail": "100.0 MB/1.2 GB · 2.5 MB/s",
            }
            rows = [
                {
                    "record_type": "Normal",
                    "chunk_index": 1,
                    "chunk_display_index": 1,
                    "chunk_total": 2,
                    "status": "upload",
                    "trip_index": 1,
                }
            ]
            procs = [
                PipelineProc(77, 120, "publish", "publish_70mai.py"),
            ]
            panel = build_upload_panel(
                temp_dir=root,
                live=live,
                processes=procs,
                rows=rows,
                types=["Normal"],
            )
            self.assertTrue(panel["active"])
            self.assertIn("р1/2", panel["title"])
            self.assertIn("Normal", panel["title"])
            self.assertIn("trip_01", panel["title"])
            self.assertAlmostEqual(panel["percent"], 8.0)
            self.assertEqual(panel["speed"], "2.5 MB/s")
            self.assertEqual(panel["eta"], "7m")
            self.assertIn("100.0 MB", panel["bytes_txt"])
            keys = {r["k"] for r in panel["rows"]}
            self.assertIn("Прогресс", keys)
            self.assertIn("Скорость", keys)
            self.assertIn("Title", keys)
            self.assertIn("Процесс", keys)
            self.assertEqual(panel["process"]["pid"], 77)
            fm = panel["filemap"]
            self.assertEqual(fm["sources"]["files"], 1)
            src_blocks = fm["sources"]["groups"][0]["blocks"]
            self.assertEqual(len(src_blocks), 1)
            self.assertEqual(src_blocks[0]["n"], "trip_01.mp4")
            self.assertTrue(src_blocks[0]["active"])
            self.assertEqual(src_blocks[0]["work"], "uploading")
            self.assertEqual(fm["sources"]["current"], ["trip_01.mp4"])
            yt_blocks = fm["outputs"]["groups"][0]["blocks"]
            self.assertEqual(yt_blocks[0]["work"], "uploading")
            self.assertEqual(fm["outputs"]["groups"][0]["camera"], "YouTube")

    def test_upload_panel_during_prefetch_import(self) -> None:
        """Prefetch import owns status.json; upload-only publish still active."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".publish_tmp"
            root.mkdir()
            (root / "Normal").mkdir()
            (root / "Normal" / "part_01.mp4").write_bytes(b"z" * 8192)
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            (root / "publish_all.log").write_text(
                f"{now}   Upload part_01.mp4: [██████████░░░░] "
                f"696.00 MB/2.26 GB (30%) | 2.8 MB/s | 4m 09s elapsed | ETA 9m 40s\n"
                f"{now} [prefetch] import chunk 2 [Normal] ∥ upload chunk 1\n",
                encoding="utf-8",
            )
            live = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "phase": "import",
                "record_type": "Normal",
                "chunk_index": 0,
                "trip_index": 0,
                "percent": 20.0,
                "detail": "2/10",
            }
            cmd = (
                "python lib/publish_70mai.py --types Normal --chunk 1 "
                "--resume-upload --upload-only"
            )
            procs = [
                PipelineProc(99, 300, "publish", "publish_70mai.py", command=cmd),
                PipelineProc(100, 60, "import", "import_70mai.py"),
            ]
            panel = build_upload_panel(
                temp_dir=root,
                live=live,
                processes=procs,
                rows=[
                    {
                        "record_type": "Normal",
                        "chunk_index": 1,
                        "chunk_display_index": 1,
                        "chunk_total": 3,
                        "status": "upload",
                        "trip_index": 1,
                    }
                ],
                types=["Normal"],
            )
            self.assertTrue(panel["active"])
            self.assertAlmostEqual(panel["percent"], 30.0)  # not import 20%
            self.assertEqual(panel["speed"], "2.8 MB/s")
            self.assertIn("part_01", panel["title"])
            self.assertIn("Normal", panel["title"])
            self.assertEqual(panel["file"], "part_01.mp4")
            fm = panel["filemap"]
            self.assertEqual(fm["sources"]["files"], 1)
            self.assertEqual(fm["sources"]["groups"][0]["blocks"][0]["n"], "part_01.mp4")
            self.assertEqual(fm["sources"]["current"], ["part_01.mp4"])

    def test_build_upload_panel_idle(self) -> None:
        panel = build_upload_panel(
            temp_dir=None,
            live={"phase": "compose", "percent": 40},
            processes=[],
            rows=[],
        )
        self.assertFalse(panel["active"])
        self.assertEqual(panel["rows"], [])
        self.assertEqual(panel["filemap"]["files"], 0)

    def test_build_upload_panel_ignores_ghost_100pct(self) -> None:
        """Finished PUT left in status.json must not keep the panel active."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".publish_tmp"
            root.mkdir()
            old = datetime.now().replace(year=2020).isoformat(timespec="seconds")
            live = {
                "ts": old,
                "phase": "upload",
                "record_type": "Normal",
                "chunk_index": 2,
                "trip_index": 1,
                "percent": 100.0,
                "detail": "377.22 MB/377.22 MB · 4.8 MB/s",
                "eta": "0s",
            }
            panel = build_upload_panel(
                temp_dir=root,
                live=live,
                processes=[],
                rows=[],
                types=["Normal"],
            )
            self.assertFalse(panel["active"])
            self.assertIsNone(panel["percent"])

    def test_upload_panel_shows_processing_wait_reason(self) -> None:
        """At 100% + URL the panel must explain post-PUT YouTube wait."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".publish_tmp"
            root.mkdir()
            (root / "Normal").mkdir()
            (root / "Normal" / "part_01.mp4").write_bytes(b"z" * 8192)
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            (root / "publish_all.log").write_text(
                f"{now}   Upload part_01.mp4: [██████████] "
                f"2.26 GB/2.26 GB (100%) | 5.8 MB/s | 6m 28s elapsed | ETA 0s\n"
                f"{now}   YouTube processing… duration still 0s "
                f"(attempt 2, retry in 20s) https://youtu.be/hi8l4blZRUQ\n",
                encoding="utf-8",
            )
            live = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "phase": "upload",
                "record_type": "Normal",
                "chunk_index": 1,
                "trip_index": 1,
                "percent": 100.0,
                "eta": "0s",
                "elapsed": "6m 28s",
                "youtube_url": "https://youtu.be/hi8l4blZRUQ",
                "reason": "YouTube processing… duration 0s (попытка 2, через 20s)",
                "detail": "YouTube processing… duration 0s (попытка 2, через 20s)",
            }
            panel = build_upload_panel(
                temp_dir=root,
                live=live,
                processes=[
                    PipelineProc(77, 400, "publish", "publish_70mai.py"),
                ],
                rows=[
                    {
                        "record_type": "Normal",
                        "chunk_index": 1,
                        "chunk_display_index": 1,
                        "chunk_total": 6,
                        "status": "upload",
                        "trip_index": 1,
                    }
                ],
                types=["Normal"],
            )
            self.assertTrue(panel["active"])
            self.assertIn("processing", panel["wait_reason"].lower())
            keys = {r["k"]: r["v"] for r in panel["rows"]}
            self.assertIn("Сейчас", keys)
            self.assertIn("processing", keys["Сейчас"].lower())

    def test_upload_queue_and_flow_on_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            normal = root / "Normal"
            normal.mkdir(parents=True)
            (normal / "part_01.mp4").write_bytes(b"x" * 2_000_000)
            (normal / "part_02.mp4").write_bytes(b"y" * 2_500_000)
            rows = [
                {
                    "record_type": "Normal",
                    "chunk_index": 1,
                    "status": "composed",
                    "trip_index": 1,
                },
                {
                    "record_type": "Normal",
                    "chunk_index": 2,
                    "status": "composed",
                    "trip_index": 1,
                },
            ]
            panel = build_upload_panel(
                temp_dir=root,
                live={"phase": "compose", "record_type": "Normal", "chunk_index": 2},
                processes=[],
                rows=rows,
                types=["Normal"],
            )
            self.assertEqual(len(panel["upload_queue"]), 2)
            self.assertEqual(panel["filemap"]["sources"]["files"], 2)
            blocks = panel["filemap"]["sources"]["groups"][0]["blocks"]
            self.assertEqual({b["work"] for b in blocks}, {"queued"})
            flow = panel["flow"]
            self.assertGreaterEqual(len(flow["nodes"]), 3)
            self.assertEqual(flow["nodes"][0]["id"], "queue")


if __name__ == "__main__":
    unittest.main()
