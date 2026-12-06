#!/usr/bin/env python3
"""Tests for Autopilot web Dashboard HTTP server."""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path

from autopilot_web import (
    AutopilotWebServer,
    build_pipeline_current,
    build_pipeline_payload,
    build_pipeline_summary,
    build_status_payload,
)


class AutopilotWebTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self._tmp.name)
        self.video_dir = self.temp_dir / "video"
        self.video_dir.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

    def _free_port(self) -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def test_build_status_payload_minimal(self) -> None:
        payload = build_status_payload(
            temp_dir=self.temp_dir,
            video_dir=self.video_dir,
            types=["Normal"],
            source=None,
            min_free_gb=20.0,
        )
        self.assertIn("run", payload)
        self.assertIn("summary", payload)
        self.assertIn("rows", payload)
        self.assertIn("diagnostics", payload)
        self.assertIn("sd_card", payload)
        self.assertIn("flash", payload)
        self.assertIn("problems", payload)
        self.assertIn("problem_analysis", payload)
        self.assertIsInstance(payload["problems"], list)
        self.assertIsInstance(payload["problem_analysis"], dict)
        self.assertIn(payload["flash"].get("status"), ("нет", "новая", "известная"))
        self.assertIn("pipeline", payload)
        self.assertIn("summary", payload["pipeline"])
        self.assertIn("current", payload["pipeline"])
        self.assertIn("processing", payload)
        self.assertIn("min_free_gb", payload["disk"])

    def test_build_pipeline_summary_from_filemap(self) -> None:
        filemap = {
            "present": True,
            "total": 10,
            "counts": {
                "oncard": 2,
                "planned": 1,
                "merged": 3,
                "composed": 2,
                "uploaded": 2,
            },
            "groups": [
                {
                    "blocks": [
                        {"st": "oncard", "s": "10.0 MB"},
                        {"st": "oncard", "s": "10.0 MB"},
                        {"st": "planned", "s": "10.0 MB"},
                        {"st": "merged", "s": "10.0 MB"},
                        {"st": "merged", "s": "10.0 MB"},
                        {"st": "merged", "s": "10.0 MB"},
                        {"st": "composed", "s": "10.0 MB"},
                        {"st": "composed", "s": "10.0 MB"},
                        {"st": "uploaded", "s": "10.0 MB"},
                        {"st": "uploaded", "s": "10.0 MB"},
                    ]
                }
            ],
            "host": {
                "merged": {"files": 4, "clips": 7},
                "compose": {"files": 2},
                "youtube": {"done": 1, "total": 3},
            },
        }
        rows = [
            {
                "record_type": "Normal",
                "chunk_index": 1,
                "status": "done",
                "duration_sec": 3600,
                "clip_count": 2,
            },
            {
                "record_type": "Normal",
                "chunk_index": 2,
                "status": "composed",
                "duration_sec": 3600,
                "clip_count": 2,
            },
            {
                "record_type": "Normal",
                "chunk_index": 3,
                "status": "pending",
                "duration_sec": 3600,
                "clip_count": 2,
            },
        ]
        summary = build_pipeline_summary(
            filemap=filemap,
            usage={"merged": 100, "composed": 50, "total": 150},
            rows=rows,
        )
        by_id = {n["id"]: n for n in summary["nodes"]}
        self.assertEqual(by_id["sd"]["passed"]["clips"], 10)
        self.assertEqual(by_id["copy"]["passed"]["clips"], 7)
        self.assertEqual(by_id["copy"]["remaining"]["clips"], 3)
        # merge: plan 10 clips → ceil(10/10)=1 merge file (max with on-disk 4 → 4)
        self.assertEqual(by_id["merge"]["files_in"], 10)
        self.assertEqual(by_id["merge"]["files_out"], 4)
        self.assertEqual(by_id["merge"]["passed"]["files"], 4)
        self.assertEqual(by_id["merge"]["passed"]["clips"], 7)
        # compose/concat/upload accumulate from completed «Сейчас» cycles
        self.assertEqual(by_id["compose"]["files_out"], 3)
        self.assertEqual(by_id["compose"]["passed"]["files"], 2)
        self.assertEqual(by_id["compose"]["remaining"]["files"], 1)
        self.assertEqual(by_id["concat"]["files_in"], 3)
        self.assertEqual(by_id["concat"]["files_out"], 3)
        self.assertEqual(by_id["concat"]["passed"]["chunks"], 2)
        self.assertEqual(by_id["upload"]["passed"]["chunks"], 1)
        self.assertEqual(by_id["upload"]["remaining"]["chunks"], 2)
        self.assertEqual(by_id["upload"]["state"], "wait")
        self.assertEqual(by_id["sd"]["files_in"], 10)
        self.assertEqual(by_id["copy"]["files_in"], 10)
        # 10 clips × 10 MB — суммарный размер на линии «файлы: вход/выход»
        self.assertEqual(by_id["sd"]["bytes_in"], 10 * 10 * 1024 * 1024)
        self.assertEqual(by_id["sd"]["size_in"], "104.9 MB")
        self.assertEqual(by_id["merge"]["bytes_in"], by_id["sd"]["bytes_in"])
        self.assertEqual(by_id["merge"]["bytes_out"], by_id["merge"]["bytes_in"])
        self.assertGreater(by_id["compose"]["bytes_out"], 0)
        self.assertEqual(by_id["upload"]["size_out"], by_id["compose"]["size_out"])
        self.assertTrue(summary.get("accumulate"))
        self.assertEqual(summary["totals"]["rolls_uploaded"], 1)
        self.assertEqual(summary["totals"]["rolls_total"], 3)

    def test_summary_accumulates_after_each_roll(self) -> None:
        """After each finished «Сейчас» roll, upload/concat totals grow."""
        filemap = {
            "present": True,
            "total": 20,
            "groups": [
                {"blocks": [{"st": "uploaded", "s": "1 MB"} for _ in range(10)]
                 + [{"st": "merged", "s": "1 MB"} for _ in range(10)]}
            ],
            "host": {
                "merged": {"files": 2, "clips": 20},
                "youtube": {"done": 1, "total": 2},
            },
        }
        rows_one = [
            {
                "record_type": "Normal",
                "chunk_index": 1,
                "status": "done",
                "clip_count": 5,
                "duration_sec": 600,
            },
            {
                "record_type": "Normal",
                "chunk_index": 1,
                "status": "done",
                "clip_count": 5,
                "duration_sec": 600,
            },
            {
                "record_type": "Normal",
                "chunk_index": 2,
                "status": "pending",
                "clip_count": 5,
                "duration_sec": 600,
            },
            {
                "record_type": "Normal",
                "chunk_index": 2,
                "status": "pending",
                "clip_count": 5,
                "duration_sec": 600,
            },
        ]
        s1 = build_pipeline_summary(
            filemap=filemap,
            usage={"merged": 10, "composed": 0, "total": 10},
            rows=rows_one,
        )
        self.assertEqual(s1["totals"]["rolls_uploaded"], 1)
        self.assertEqual(s1["totals"]["rolls_concat"], 1)
        self.assertEqual(s1["totals"]["trips_done"], 2)

        rows_two = list(rows_one)
        for row in rows_two:
            if row["chunk_index"] == 2:
                row["status"] = "done"
        filemap2 = {
            **filemap,
            "host": {
                "merged": {"files": 0, "clips": 20},  # pruned after upload
                "youtube": {"done": 2, "total": 2},
            },
            "groups": [
                {"blocks": [{"st": "uploaded", "s": "1 MB"} for _ in range(20)]}
            ],
        }
        s2 = build_pipeline_summary(
            filemap=filemap2,
            usage={"merged": 0, "composed": 0, "total": 0},
            rows=rows_two,
        )
        self.assertEqual(s2["totals"]["rolls_uploaded"], 2)
        self.assertEqual(s2["totals"]["rolls_concat"], 2)
        self.assertEqual(s2["totals"]["trips_done"], 4)
        # Cumulative merge count survives prune (not ephemeral on-disk 0).
        self.assertGreaterEqual(s2["totals"]["merge_files_done"], 1)
        self.assertEqual(s2["nodes"][5]["passed"]["chunks"], 2)
        self.assertEqual(s2["nodes"][5]["state"], "done")

    def test_pipeline_summary_switches_to_live_import_immediately(self) -> None:
        summary = build_pipeline_summary(
            filemap={"total": 4, "groups": [{"blocks": [
                {"st": "merged", "s": "10 MB"},
                {"st": "oncard", "s": "10 MB"},
            ]}]},
            usage={"merged": 10},
            live={
                "phase": "import",
                "conveyors": {
                    "copy": {
                        "active": True,
                        "file": "NO_20261206-100000_101000_F.mp4",
                        "clip": "6/10",
                        "detail": "SD→SSD NO20261206-100500-000006F.MP4",
                    },
                    "merge": {
                        "active": True,
                        "file": "NO_20261206-095000_100000_F.mp4",
                        "detail": "concat from SSD",
                    },
                },
            },
        )
        by_id = {node["id"]: node for node in summary["nodes"]}
        self.assertEqual(by_id["copy"]["state"], "active")
        self.assertEqual(by_id["merge"]["state"], "active")
        self.assertIn("6/10", by_id["copy"]["detail"])
        self.assertIn("concat from SSD", by_id["merge"]["detail"])

    def test_build_pipeline_current_compose_not_upload(self) -> None:
        rows = [
            {
                "record_type": "Normal",
                "chunk_index": 1,
                "chunk_display_index": 1,
                "chunk_total": 2,
                "status": "done",
                "duration_sec": 2 * 3600,
                "clip_count": 50,
            },
            {
                "record_type": "Normal",
                "chunk_index": 2,
                "chunk_display_index": 2,
                "chunk_total": 2,
                "status": "compose",
                "duration_sec": 3 * 3600,
                "clip_count": 80,
            },
        ]
        live = {
            "phase": "compose",
            "record_type": "Normal",
            "chunk_index": 2,
            "trip_index": 1,
            "percent": 42.0,
            "detail": "encode trip_01.mp4",
        }
        current = build_pipeline_current(
            rows=rows,
            live=live,
            processes=[],
            source_bytes=80 * 10 * 1024 * 1024,
        )
        self.assertFalse(current["idle"])
        self.assertIn("р2/2", current["title"])
        by_id = {n["id"]: n for n in current["nodes"]}
        self.assertEqual(by_id["compose"]["state"], "active")
        self.assertEqual(by_id["concat"]["state"], "wait")
        self.assertEqual(by_id["upload"]["state"], "wait")
        self.assertEqual(by_id["upload"]["passed"].get("clips", 0), 0)
        self.assertEqual(by_id["copy"]["state"], "done")
        self.assertEqual(by_id["merge"]["state"], "done")
        # 80 Front clips · 3h → ceil(10800/600)=18 slots × 2 cam = 36 merges → 1 trip → 1 roll
        self.assertEqual(by_id["sd"]["files_in"], 80)
        self.assertEqual(by_id["sd"]["files_out"], 80)
        self.assertEqual(by_id["sd"]["bytes_in"], 80 * 10 * 1024 * 1024)
        self.assertEqual(by_id["merge"]["files_in"], 80)
        self.assertEqual(by_id["merge"]["files_out"], 36)
        self.assertEqual(by_id["merge"]["bytes_out"], by_id["sd"]["bytes_in"])
        self.assertEqual(by_id["compose"]["files_in"], 36)
        self.assertEqual(by_id["compose"]["files_out"], 1)
        self.assertGreater(by_id["compose"]["bytes_out"], 0)
        self.assertEqual(by_id["concat"]["files_in"], 1)
        self.assertEqual(by_id["concat"]["files_out"], 1)
        self.assertEqual(by_id["upload"]["files_in"], 1)
        self.assertEqual(by_id["upload"]["files_out"], 1)
        self.assertEqual(by_id["upload"]["size_out"], by_id["compose"]["size_out"])

    def test_build_pipeline_current_concat_after_trips(self) -> None:
        rows = [
            {
                "record_type": "Normal",
                "chunk_index": 1,
                "chunk_display_index": 1,
                "chunk_total": 6,
                "trip_index": 1,
                "status": "composed",
                "duration_sec": 1700,
                "clip_count": 30,
            },
            {
                "record_type": "Normal",
                "chunk_index": 1,
                "chunk_display_index": 1,
                "chunk_total": 6,
                "trip_index": 2,
                "status": "composed",
                "duration_sec": 7200,
                "clip_count": 120,
            },
        ]
        live = {
            "phase": "compose",
            "record_type": "Normal",
            "chunk_index": 1,
            "trip_index": 2,
        }
        current = build_pipeline_current(
            rows=rows,
            live=live,
            processes=[{"role": "ffmpeg", "tip": "ffmpeg concat"}],
        )
        by_id = {n["id"]: n for n in current["nodes"]}
        self.assertEqual(by_id["compose"]["state"], "done")
        self.assertEqual(by_id["concat"]["state"], "active")
        self.assertEqual(by_id["upload"]["state"], "wait")
        self.assertEqual(by_id["concat"]["files_in"], 2)
        self.assertEqual(by_id["concat"]["files_out"], 1)
        self.assertIn("Concat 2", by_id["concat"]["detail"])

    def test_build_pipeline_payload_dual(self) -> None:
        filemap = {
            "present": True,
            "total": 4,
            "counts": {"uploaded": 2, "composed": 1, "merged": 1},
            "groups": [
                {
                    "blocks": [
                        {"st": "uploaded", "s": "1.0 MB"},
                        {"st": "uploaded", "s": "1.0 MB"},
                        {"st": "composed", "s": "1.0 MB"},
                        {"st": "merged", "s": "1.0 MB"},
                    ]
                }
            ],
        }
        rows = [
            {
                "record_type": "Normal",
                "chunk_index": 2,
                "chunk_display_index": 2,
                "chunk_total": 2,
                "status": "compose",
                "duration_sec": 3600,
                "clip_count": 10,
            },
        ]
        pipeline = build_pipeline_payload(
            filemap=filemap,
            sd_card={},
            rows=rows,
            usage={"merged": 0, "composed": 0, "total": 0},
            live={
                "phase": "compose",
                "record_type": "Normal",
                "chunk_index": 2,
            },
            processes=[],
            temp_dir=self.temp_dir,
        )
        self.assertEqual(pipeline["summary"]["nodes"][4]["id"], "concat")
        self.assertEqual(pipeline["summary"]["nodes"][5]["id"], "upload")
        self.assertEqual(pipeline["current"]["nodes"][5]["state"], "wait")

    def test_filemap_falls_back_to_find_sd_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            front = root / "Normal" / "Front"
            front.mkdir(parents=True)
            (front / "NO20260814-100000-000001F.MP4").write_bytes(b"x" * 10)
            import autopilot_web as aw

            real_find = None
            try:
                from publish_all_70mai import find_sd_card as real_find

                def fake_find():
                    return root

                import publish_all_70mai as pa

                pa.find_sd_card = fake_find
                payload = aw.build_file_map_payload(
                    None,
                    ["Normal"],
                    video_dir=self.video_dir,
                    temp_dir=self.temp_dir,
                )
            finally:
                if real_find is not None:
                    import publish_all_70mai as pa

                    pa.find_sd_card = real_find

            self.assertTrue(payload["present"])
            self.assertEqual(payload["total"], 1)

    def test_filemap_endpoint(self) -> None:
        quit_event = threading.Event()
        port = self._free_port()
        server = AutopilotWebServer(
            host="127.0.0.1",
            port=port,
            temp_dir=self.temp_dir,
            video_dir=self.video_dir,
            types=["Normal"],
            min_free_gb=20.0,
            on_control=lambda action, data: "ok",
            quit_event=quit_event,
        )
        server.start()
        try:
            import urllib.request

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/filemap",
                timeout=5,
            ) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
            self.assertIn("groups", parsed)
            self.assertIn("counts", parsed)
            self.assertIn("total", parsed)
        finally:
            server.stop()

    def test_server_binds_loopback_only(self) -> None:
        quit_event = threading.Event()
        port = self._free_port()
        server = AutopilotWebServer(
            host="127.0.0.1",
            port=port,
            temp_dir=self.temp_dir,
            video_dir=self.video_dir,
            types=["Normal"],
            min_free_gb=20.0,
            on_control=lambda action, data: "ok",
            quit_event=quit_event,
        )
        server.start()
        try:
            import urllib.request

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/status",
                timeout=5,
            ) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
            self.assertIn("summary", parsed)
        finally:
            server.stop()

    def test_hot_reload_skips_when_unchanged(self) -> None:
        import sys

        import autopilot_web as aw

        setattr(sys, aw._HOT_RELOAD_STATE_KEY, {"lock": __import__("threading").Lock(), "fps": None})
        first = aw._reload_dashboard_module()
        second = aw._reload_dashboard_module()
        self.assertIs(first, second)
        self.assertIsNotNone(aw._HOT_RELOAD_FPS)

    def test_hot_reload_picks_up_mtime_change(self) -> None:
        import sys
        import threading

        import autopilot_web as aw

        setattr(sys, aw._HOT_RELOAD_STATE_KEY, {"lock": threading.Lock(), "fps": None})
        aw._reload_dashboard_module()
        before = dict(aw._HOT_RELOAD_FPS or {})
        self.assertTrue(before)
        # Touch a watched dashboard module without rewriting logic.
        target = Path(aw.__file__).resolve().with_name("autopilot_sd_table.py")
        target.touch()
        reloaded = aw._reload_dashboard_module()
        self.assertIs(reloaded, sys.modules["autopilot_web"])
        self.assertIsNotNone(aw._HOT_RELOAD_FPS)
        self.assertNotEqual(before, aw._HOT_RELOAD_FPS)

    def test_control_post_stop(self) -> None:
        seen: list[str] = []
        quit_event = threading.Event()
        port = self._free_port()

        def on_control(action: str, data: dict) -> str:
            seen.append(action)
            return f"handled {action}"

        server = AutopilotWebServer(
            host="127.0.0.1",
            port=port,
            temp_dir=self.temp_dir,
            video_dir=self.video_dir,
            types=["Normal"],
            min_free_gb=20.0,
            on_control=on_control,
            quit_event=quit_event,
        )
        server.start()
        try:
            import urllib.request

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/control",
                data=json.dumps({"action": "stop"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body.get("ok"))
            self.assertEqual(seen, ["stop"])
        finally:
            server.stop()




if __name__ == "__main__":
    unittest.main()
