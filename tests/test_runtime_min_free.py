#!/usr/bin/env python3
"""Hot-reloadable min_free_gb via runtime override + autopilot control."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import runtime_config


class RuntimeMinFreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.override = Path(self._tmp.name) / "70mai_runtime.json"
        self._path_patch = mock.patch.object(
            runtime_config, "OVERRIDE_CONFIG_PATH", self.override
        )
        self._path_patch.start()
        self.addCleanup(self._path_patch.stop)
        runtime_config.reload_runtime_config(force=True)

    def test_default_is_ten(self) -> None:
        self.assertEqual(runtime_config.DEFAULTS["autopilot"]["min_free_gb"], 10.0)

    def test_update_writes_override_and_reloads(self) -> None:
        runtime_config.update_autopilot_setting("min_free_gb", 7.5)
        self.assertTrue(self.override.is_file())
        settings = runtime_config.autopilot_settings(force=True)
        self.assertEqual(settings["min_free_gb"], 7.5)


class AutopilotMinFreeControlTests(unittest.TestCase):
    def test_handle_control_updates_setting(self) -> None:
        import autopilot

        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            override = temp_dir / "70mai_runtime.json"
            with mock.patch.object(runtime_config, "OVERRIDE_CONFIG_PATH", override):
                runtime_config.reload_runtime_config(force=True)
                sup = autopilot.AutopilotSupervisor(
                    temp_dir=temp_dir,
                    video_dir=temp_dir / "video",
                    types=["Normal"],
                    host="127.0.0.1",
                    port=0,
                    min_free_gb=10.0,
                    open_browser=False,
                    publish_args=[],
                    dashboard_only=True,
                )
                msg = sup.handle_control("min_free_gb", {"min_free_gb": 12})
                self.assertIn("12", msg)
                self.assertEqual(sup.min_free_gb, 12.0)
                self.assertEqual(
                    runtime_config.autopilot_settings(force=True)["min_free_gb"],
                    12,
                )


if __name__ == "__main__":
    unittest.main()
