#!/usr/bin/env python3
"""New SD card: wipe host workdir + flash status for Dashboard."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from card_identity import (  # noqa: E402
    card_flash_status,
    is_new_sd_card,
    refresh_card_identity,
)
from publish_70mai import wipe_host_workdir  # noqa: E402
from publish_state import (  # noqa: E402
    get_or_create_card_id,
    read_host_session_card_id,
    stamp_host_session,
)


class NewCardWipeTests(unittest.TestCase):
    def test_wipe_host_workdir_removes_merges_and_compose(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "video"
            temp = root / ".publish_tmp"
            merge = video / "Normal" / "Front" / "NO_x.mp4"
            merge.parent.mkdir(parents=True)
            merge.write_bytes(b"m" * 1500)
            compose = temp / "Normal" / "trip_01.mp4"
            compose.parent.mkdir(parents=True)
            compose.write_bytes(b"c" * 800)

            freed = wipe_host_workdir(video, temp, types=["Normal"])
            self.assertGreaterEqual(freed, 2300)
            self.assertFalse(merge.exists())
            self.assertFalse(compose.exists())

    def test_is_new_then_known_after_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sd = root / "sd"
            video = root / "video"
            temp = root / ".publish_tmp"
            video.mkdir()
            temp.mkdir()
            (sd / "Normal" / "Front").mkdir(parents=True)
            (sd / "Normal" / "Back").mkdir(parents=True)

            self.assertTrue(is_new_sd_card(sd, temp_dir=temp))
            flash = card_flash_status(sd, temp_dir=temp)
            self.assertTrue(flash["is_new"])
            self.assertEqual(flash["status"], "новая")

            card_id = get_or_create_card_id(sd, create=True)
            refresh_card_identity(
                sd,
                card_id,
                local_dir=temp,
                video_dir=video,
                types=["Normal"],
            )
            self.assertFalse(is_new_sd_card(sd, temp_dir=temp))
            self.assertEqual(read_host_session_card_id(temp), card_id)
            flash2 = card_flash_status(sd, temp_dir=temp)
            self.assertFalse(flash2["is_new"])
            self.assertEqual(flash2["status"], "известная")

    def test_host_session_mismatch_is_new(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sd = root / "sd"
            temp = root / ".publish_tmp"
            temp.mkdir()
            (sd / "Normal" / "Front").mkdir(parents=True)
            (sd / "Normal" / "Back").mkdir(parents=True)
            card_id = get_or_create_card_id(sd, create=True)
            refresh_card_identity(sd, card_id, local_dir=temp)
            stamp_host_session(temp, "other-card-id")
            self.assertTrue(is_new_sd_card(sd, temp_dir=temp, card_id=card_id))


if __name__ == "__main__":
    unittest.main()
