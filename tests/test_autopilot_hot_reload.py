#!/usr/bin/env python3
"""Outer autopilot supervisor hot-reload helpers."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import autopilot


class HotReloadResumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_mark_only_when_running(self) -> None:
        with mock.patch(
            "autopilot_control.read_run_state",
            return_value={"phase": "waiting_card"},
        ):
            self.assertFalse(autopilot.mark_hot_reload_resume(self.temp_dir))
        self.assertFalse(autopilot.hot_reload_resume_path(self.temp_dir).is_file())

        with mock.patch(
            "autopilot_control.read_run_state",
            return_value={"phase": "running"},
        ):
            self.assertTrue(autopilot.mark_hot_reload_resume(self.temp_dir))
        self.assertTrue(autopilot.hot_reload_resume_path(self.temp_dir).is_file())
        self.assertTrue(autopilot.consume_hot_reload_resume(self.temp_dir))
        self.assertFalse(autopilot.hot_reload_resume_path(self.temp_dir).is_file())
        self.assertFalse(autopilot.consume_hot_reload_resume(self.temp_dir))

    def test_watch_paths_include_pipeline(self) -> None:
        names = {p.name for p in autopilot._worker_restart_watch_paths()}
        self.assertIn("autopilot.py", names)
        self.assertIn("publish_all_70mai.py", names)
        self.assertIn("import_70mai.py", names)
        self.assertIn("compose_2cam_70mai.py", names)
        # UI modules stay on in-process reload — not in worker-restart set.
        self.assertNotIn("autopilot_web.py", names)
        self.assertNotIn("autopilot_sd_table.py", names)


class TakeoverExcludesParentTests(unittest.TestCase):
    def test_pids_matching_skips_ppid(self) -> None:
        me = os.getpid()
        parent = os.getppid()
        lines = [
            f"{me} python lib/autopilot.py --worker",
            f"{parent} python lib/autopilot.py",
            "999 python lib/autopilot.py --no-browser",
        ]
        with mock.patch(
            "publish_all_70mai._ps_ax_lines",
            return_value=lines,
        ):
            pids = autopilot._pids_matching(autopilot._AUTOPILOT_CMD_RE)
        self.assertEqual(pids, [999])


if __name__ == "__main__":
    unittest.main()
