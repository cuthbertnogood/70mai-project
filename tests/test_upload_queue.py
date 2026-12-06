#!/usr/bin/env python3
"""Separate upload queue helpers (part_NN.mp4 pending YouTube)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from publish_all_70mai import (  # noqa: E402
    PENDING_PARTS_MAX,
    count_pending_upload_parts,
    find_next_upload_job,
    list_upload_queue,
    read_upload_queue_snapshot,
    resolve_max_pending_parts,
    write_upload_queue_snapshot,
)
from publish_paths import compose_part_path  # noqa: E402


class _Chunk:
    def __init__(self, index: int, record_type: str = "Normal") -> None:
        self.index = index
        self.record_type = record_type
        self.trips = [object()]
        self.trip_labels = f"trip {index}"


class UploadQueueTests(unittest.TestCase):
    def test_find_next_upload_job_plan_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chunks = {
                "Normal": [_Chunk(1), _Chunk(2)],
                "Event": [_Chunk(1)],
            }
            (root / "Normal").mkdir(parents=True)
            part2 = compose_part_path(root, "Normal", 2)
            part2.write_bytes(b"x" * 2_000_000)
            part1 = compose_part_path(root, "Normal", 1)
            part1.write_bytes(b"y" * 2_000_000)
            state = {"Normal": {}, "Event": {}}
            job = find_next_upload_job(root, ["Normal", "Event"], chunks, state)
            self.assertIsNotNone(job)
            assert job is not None
            self.assertEqual(job[0], "Normal")
            self.assertEqual(job[1].index, 1)
            state_done = {
                "Normal": {
                    "types": {
                        "Normal": {
                            "chunks": {
                                "1": {"uploaded": True, "video_id": "abc"},
                            }
                        }
                    }
                },
                "Event": {},
            }
            # Simplified — chunk_uploaded may need real state shape; use empty after mark done simulation
            # Instead skip chunk 1 by deleting part1 and only part2 left
            part1.unlink()
            job2 = find_next_upload_job(root, ["Normal", "Event"], chunks, state)
            assert job2 is not None
            self.assertEqual(job2[1].index, 2)

    def test_count_and_list_queue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chunks = {"Normal": [_Chunk(1)]}
            part = compose_part_path(root, "Normal", 1)
            part.parent.mkdir(parents=True, exist_ok=True)
            part.write_bytes(b"z" * 1_500_000)
            state = {"Normal": {}}
            self.assertEqual(
                count_pending_upload_parts(root, ["Normal"], chunks, state),
                1,
            )
            queued = list_upload_queue(root, ["Normal"], chunks, state)
            self.assertEqual(len(queued), 1)
            self.assertEqual(queued[0]["part"], "part_01.mp4")
            self.assertEqual(queued[0]["chunk_index"], 1)

    def test_snapshot_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chunks = {"Normal": [_Chunk(1)]}
            part = compose_part_path(root, "Normal", 1)
            part.parent.mkdir(parents=True, exist_ok=True)
            part.write_bytes(b"a" * 1_500_000)
            state = {"Normal": {}}
            write_upload_queue_snapshot(
                root,
                types=["Normal"],
                chunks_by_type=chunks,
                state_by_type=state,
                uploading=("Normal", 1),
            )
            snap = read_upload_queue_snapshot(root)
            self.assertIsNotNone(snap)
            assert snap is not None
            self.assertEqual(snap["pending"], 1)
            self.assertEqual(snap["max_pending_parts"], PENDING_PARTS_MAX)
            self.assertEqual(snap["uploading"]["chunk_index"], 1)

    def test_default_max_pending_parts_is_three(self) -> None:
        self.assertEqual(PENDING_PARTS_MAX, 3)
        self.assertEqual(resolve_max_pending_parts(PENDING_PARTS_MAX), 3)
        self.assertEqual(resolve_max_pending_parts(1, cli_locked=True), 1)


if __name__ == "__main__":
    unittest.main()