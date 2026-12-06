#!/usr/bin/env python3
"""Tests for persistent problem / bottleneck log."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

from problem_log import (
    analysis_is_fresh,
    analyze_problem_log,
    append_problem,
    collect_problem_payload,
    problem_analysis_path,
    problem_log_path,
    read_recent_problems,
    refresh_problem_log,
    start_problem_log_watcher,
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

    def test_ignores_informational_oauth_and_sd_wait(self) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        (self.temp / "publish_all.log").write_text(
            f"{now} Waiting for 70mai SD card (poll every 15s)...\n"
            f"{now} OAuth (SD): /Volumes/NO NAME/.70mai/auth\n"
            f"{now} QUOTA NOTE: 6 upload(s) pending, 6 of ~6 daily slot(s) left. OK to proceed.\n"
            f"{now} YouTube upload ready (network + OAuth OK)\n"
            f"{now} ERROR: Disk free 0.1 GB < 20 GB reserve — cannot compose\n",
            encoding="utf-8",
        )
        added = sync_problem_log(self.temp)
        self.assertEqual(added, 1)
        payload = collect_problem_payload(self.temp, limit=10)
        joined = "\n".join(payload["lines"])
        self.assertIn("Disk free", joined)
        self.assertNotIn("Waiting for 70mai", joined)
        self.assertNotIn("upload ready", joined)

    def test_background_watcher_writes_analysis(self) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        (self.temp / "publish_all.log").write_text(
            f"{now} ERROR: background watcher compose failed\n",
            encoding="utf-8",
        )
        stop = threading.Event()
        thread = start_problem_log_watcher(
            self.temp, stop, interval_sec=60.0
        )
        deadline = time.time() + 2.0
        while time.time() < deadline and not problem_analysis_path(self.temp).is_file():
            time.sleep(0.05)
        stop.set()
        thread.join(timeout=2.0)
        self.assertTrue(problem_log_path(self.temp).is_file())
        self.assertTrue(problem_analysis_path(self.temp).is_file())
        analysis = json.loads(
            problem_analysis_path(self.temp).read_text(encoding="utf-8")
        )
        self.assertGreaterEqual(int(analysis.get("total") or 0), 1)
        self.assertEqual(analysis.get("mode"), "background")

    def test_ui_payload_skips_resync_when_analysis_fresh(self) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        (self.temp / "publish_all.log").write_text(
            f"{now} ERROR: first boom\n",
            encoding="utf-8",
        )
        refresh_problem_log(self.temp)
        self.assertTrue(analysis_is_fresh(self.temp))
        # New line after background tick — UI path must not pick it up while fresh.
        (self.temp / "publish_all.log").write_text(
            f"{now} ERROR: first boom\n"
            f"{now} ERROR: second boom while fresh\n",
            encoding="utf-8",
        )
        payload = collect_problem_payload(self.temp, limit=20)
        joined = "\n".join(payload["lines"])
        self.assertIn("first boom", joined)
        self.assertNotIn("second boom while fresh", joined)
        forced = collect_problem_payload(self.temp, limit=20, sync=True)
        self.assertIn("second boom while fresh", "\n".join(forced["lines"]))

    def test_recent_sorted_by_event_time(self) -> None:
        # Append-order puts the old error last; UI/analysis must prefer event time.
        append_problem(
            self.temp,
            kind="error",
            message="fresh merge failed",
            source="test",
            ts="2026-12-06T12:00:00Z",
            fingerprint="fresh-err",
        )
        append_problem(
            self.temp,
            kind="upload",
            message="stale oauth missing",
            source="test",
            ts="2026-09-19T10:00:00Z",
            fingerprint="stale-up",
        )
        recent = read_recent_problems(self.temp, limit=1)
        self.assertEqual(len(recent), 1)
        self.assertIn("fresh merge failed", recent[0]["message"])
        analysis = analyze_problem_log(self.temp)
        self.assertIn("fresh merge failed", analysis["latest_error"])


if __name__ == "__main__":
    unittest.main()
