#!/usr/bin/env python3
"""Tests for persistent problem / bottleneck log."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from problem_log import (
    analyze_problem_log,
    collect_problem_payload,
    problem_log_path,
    sync_problem_log,
)


class ProblemLogTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.temp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_sync_extracts_errors_and_bottleneck(self) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        (self.temp / "publish_all.log").write_text(
            f"{now} [copy] Front 1/10: ok in 2s\n"
            f"{now} Import had merge failure(s) — auto-retry 2/3 in 15s…\n"
            f"{now} ERROR: compose failed for trip_01\n",
            encoding="utf-8",
        )
        (self.temp / "autopilot_status.json").write_text(
            json.dumps(
                {
                    "phase": "import",
                    "stalled": False,
                    "conveyors": {
                        "copy": {
                            "active": True,
                            "file": "NO_x_F.mp4",
                            "detail": "SD→SSD clip.MP4",
                        },
                        "merge": {"active": False, "detail": "idle"},
                    },
                }
            ),
            encoding="utf-8",
        )
        added = sync_problem_log(self.temp)
        self.assertGreaterEqual(added, 2)
        payload = collect_problem_payload(self.temp, limit=20)
        joined = "\n".join(payload["lines"])
        self.assertIn("auto-retry", joined)
        self.assertIn("compose failed", joined)
        self.assertIn("узкое место", joined)
        analysis = payload["analysis"]
        self.assertGreaterEqual(analysis["total"], 2)
        self.assertTrue(analysis.get("latest_bottleneck") or analysis.get("latest_error"))
        self.assertTrue(problem_log_path(self.temp).is_file())

    def test_dedup_on_second_sync(self) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        (self.temp / "publish_all.log").write_text(
            f"{now} ERROR: boom once\n",
            encoding="utf-8",
        )
        first = sync_problem_log(self.temp)
        second = sync_problem_log(self.temp)
        self.assertGreaterEqual(first, 1)
        self.assertEqual(second, 0)

    def test_repair_and_bad_clip_sources(self) -> None:
        (self.temp / "repair_log.jsonl").write_text(
            json.dumps(
                {
                    "ts": "2026-12-06T09:00:00Z",
                    "action": "diagnosed",
                    "detail": "Missing merges",
                    "record_type": "Normal",
                    "camera": "",
                    "code": "compose_gap",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (self.temp / "bad_clips.jsonl").write_text(
            json.dumps(
                {
                    "ts": "2026-12-06 11:00:00",
                    "name": "NO2026B.MP4",
                    "record_type": "Normal",
                    "camera": "Back",
                    "reason": "concat input error",
                    "action": "deleted_sd",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        sync_problem_log(self.temp)
        analysis = analyze_problem_log(self.temp)
        self.assertGreaterEqual(analysis["counts"].get("repair", 0), 1)
        self.assertGreaterEqual(analysis["counts"].get("bad_clip", 0), 1)
        self.assertIn(analysis["top_kind"], {"repair", "bad_clip"})


if __name__ == "__main__":
    unittest.main()
