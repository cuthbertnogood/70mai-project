#!/usr/bin/env python3
"""Autopilot: per-~2h video conveyor with SD→SSD staging.

For each pending chunk (~120 min of trips, or one Event/Parking mega-file):
  1. if SSD merges already cover the window → skip import
  2. else copy only that window SD→SSD, then concat on SSD
  3. compose 2-cam ~2h MP4; delete 10-min merges (after-compose)
  4. upload queue (background ``--upload-only`` on ready ``part_NN.mp4``)
  5. prep continues import (even if upload queue is full) → compose waits for a
     free part slot (``--max-pending-parts`` / ``max_pending_parts``); prefetch next

Disable overlap / legacy sequential upload: ``--no-overlap``.
Disable prefetch: ``--no-prefetch-import``. Run: ./scripts/publish_all_70mai.sh --wait
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from import_70mai import format_duration, format_log_line, log as _console_log
from host_perf import HostSampler, append_trace
from import_70mai import EXIT_MERGE_NEEDS_USER
from autopilot_control import (
    EXIT_REPAIR_RETRY,
    EXIT_SKIP_CHUNK,
    EXIT_USER_STOP,
    consume_control,
    control_targets_chunk,
    defer_chunk,
    handle_chunk_control,
    is_chunk_deferred,
    peek_control,
)
from plan_estimate import (
    DEFAULT_SESSION_GAP,
    SINGLE_VIDEO_TYPES,
    format_youtube_quota_note,
    build_plan,
)
from publish_70mai import chunk_uploaded, prune_stale_parts_for_plan, trip_uploaded
from publish_state import AuthStore, StateStore

_log_sink = None


def log(msg: str) -> None:
    """Print to terminal and mirror to publish_all.log when tee is active."""
    _console_log(msg)
    if _log_sink is not None:
        _log_sink.write(format_log_line(msg) + "\n")
        _log_sink.flush()


def setup_log_tee(path: Path) -> None:
    global _log_sink
    path.parent.mkdir(parents=True, exist_ok=True)
    _log_sink = path.open("a", encoding="utf-8")


def close_log_tee() -> None:
    global _log_sink
    if _log_sink is not None:
        _log_sink.close()
        _log_sink = None

DEFAULT_SOURCE = Path("/Volumes/Untitled")
DEFAULT_TYPES = ["Normal", "Event", "Parking"]
DEFAULT_VIDEO_DIR = Path("video/Output")
DEFAULT_TEMP_DIR = Path("video/Output/.publish_tmp")
DEFAULT_LOG = DEFAULT_TEMP_DIR / "publish_all.log"
IMPORT_CHUNK_MINUTES = 10.0
IMPORT_MERGE_RETRY_MAX = 3
IMPORT_MERGE_RETRY_DELAY_SEC = 15
# Atomic mkdir lock (portable; macOS has no flock). Pid lives in lock/pid.
# Legacy: a plain file at this path is migrated away on acquire/release.
LOCK_DIR = DEFAULT_TEMP_DIR / ".publish_all.lock"
SD_POLL_SEC = 15
PUBLISH_WAIT_SEC = 30
PUBLISH_WAIT_MAX_SEC = 90
# Prep pauses while this many composed parts wait for YouTube (disk cap).
PENDING_PARTS_MAX = 3
UPLOAD_QUEUE_POLL_SEC = 5.0
PREP_QUEUE_PAUSE_SEC = 15.0
_PUBLISH_CMD_RE = re.compile(r"(?:^|[\s/])publish_70mai\.py(?:\s|$)")

# Directories that indicate a 70mai SD card layout.
SD_MARKERS = (
    ("Normal", "Front"),
    ("Normal", "Back"),
)


def find_sd_card() -> Path | None:
    candidates: list[Path] = []
    if DEFAULT_SOURCE.is_dir() and _looks_like_70mai_sd(DEFAULT_SOURCE):
        candidates.append(DEFAULT_SOURCE.resolve())
    volumes = Path("/Volumes")
    if volumes.is_dir():
        for vol in sorted(volumes.iterdir()):
            if vol.name.startswith("."):
                continue
            if _looks_like_70mai_sd(vol):
                candidates.append(vol.resolve())
    if not candidates:
        return None
    # Prefer Untitled, else first match.
    for c in candidates:
        if c.name == "Untitled":
            return c
    return candidates[0]


def _looks_like_70mai_sd(path: Path) -> bool:
    return all((path / rec / cam).is_dir() for rec, cam in SD_MARKERS)


def wait_for_sd(*, poll_sec: int = SD_POLL_SEC) -> Path:
    log(f"Waiting for 70mai SD card (poll every {poll_sec}s)...")
    while True:
        sd = find_sd_card()
        if sd:
            log(f"SD card found: {sd}")
            return sd
        time.sleep(poll_sec)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _ps_ax_lines() -> list[str]:
    try:
        out = subprocess.run(
            ["ps", "ax", "-o", "pid=,command="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return []
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def _import_pids() -> list[int]:
    """PIDs running import_70mai.py (python)."""
    pids: list[int] = []
    for line in _ps_ax_lines():
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        pid_s, cmd = parts
        if "import_70mai" not in cmd:
            continue
        if "python" not in cmd.lower():
            continue
        try:
            pids.append(int(pid_s))
        except ValueError:
            continue
    return pids


def _is_publish_70mai_cmd(cmd: str) -> bool:
    if "publish_all_70mai" in cmd:
        return False
    if not _PUBLISH_CMD_RE.search(cmd):
        return False
    # Ignore shell one-liners that merely mention the script name (pgrep, tail, etc.).
    return "python" in cmd.lower()


def _publish_pids() -> list[int]:
    """PIDs running publish_70mai.py (not publish_all_70mai.py or shell wrappers)."""
    pids: list[int] = []
    for line in _ps_ax_lines():
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        pid_s, cmd = parts
        if not _is_publish_70mai_cmd(cmd):
            continue
        try:
            pids.append(int(pid_s))
        except ValueError:
            continue
    return pids


def _orphan_ffmpeg_pids() -> list[int]:
    pids: list[int] = []
    for line in _ps_ax_lines():
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        pid_s, cmd = parts
        tokens = cmd.split()
        if not tokens:
            continue
        # argv0 must be ffmpeg — never match shells that only mention ffmpeg in text.
        if Path(tokens[0]).name != "ffmpeg":
            continue
        if (
            ".publish_tmp" not in cmd
            and "/chunk_" not in cmd
            and ".merge_stage" not in cmd
            and "video/Output" not in cmd
        ):
            continue
        try:
            pids.append(int(pid_s))
        except ValueError:
            continue
    return pids


def kill_orphan_ffmpeg() -> None:
    pids = _orphan_ffmpeg_pids()
    if pids:
        _kill_pids(pids, label="orphan ffmpeg")


def _kill_pids(pids: list[int], *, label: str) -> None:
    targets = [p for p in pids if p != os.getpid()]
    if not targets:
        return
    log(f"Sending SIGTERM to {label}: {targets}")
    for pid in targets:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    time.sleep(3)
    survivors = [p for p in targets if _pid_alive(p)]
    if survivors:
        log(f"Sending SIGKILL to {label}: {survivors}")
        for pid in survivors:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        time.sleep(1)


def force_takeover_pipeline(*, lock_pid: int | None = None) -> None:
    """Stop previous autopilot workers so a console restart can take the lock."""
    kill_orphan_ffmpeg()
    _kill_pids(_import_pids(), label="import_70mai.py")
    _kill_pids(_publish_pids(), label="publish_70mai.py")
    if lock_pid and lock_pid != os.getpid() and _pid_alive(lock_pid):
        _kill_pids([lock_pid], label="publish_all_70mai.py")


def ensure_publish_slot(
    *,
    wait_sec: int = PUBLISH_WAIT_SEC,
    max_wait_sec: int = PUBLISH_WAIT_MAX_SEC,
    force: bool = False,
) -> None:
    """Wait for publish_70mai.py to finish; kill stale/orphan processes on timeout or --force-restart."""
    if force:
        force_takeover_pipeline()
        return

    waited = 0
    while True:
        pids = _publish_pids()
        if not pids:
            return
        if waited >= max_wait_sec:
            log(
                f"publish_70mai.py still running after {waited}s (pids {pids}) — killing stale process(es)"
            )
            _kill_pids(pids, label="publish_70mai.py")
            if _publish_pids():
                log("ERROR: publish_70mai.py did not stop after SIGKILL")
                raise SystemExit(1)
            return
        log(f"Another publish_70mai.py is running (pids {pids}) — waiting {wait_sec}s...")
        time.sleep(wait_sec)
        waited += wait_sec


def _ask_console_restart(pid: int) -> bool:
    """Interactive confirm when lock is held (TTY only)."""
    log(
        f"Другой автопилот уже работает (pid {pid}, lock {LOCK_DIR}).\n"
        f"  Перезапустить его сейчас? [y/N]\n"
        f"  Или сразу: ./scripts/publish_all_70mai.sh --force-restart …"
    )
    if not sys.stdin.isatty():
        return False
    try:
        ans = input("Перезапуск [y/N]: ").strip().lower()
    except EOFError:
        return False
    return ans in ("y", "yes", "д", "да")


def _read_lock_pid() -> int:
    """Pid from lock dir (or legacy plain-file lock)."""
    pid_path = LOCK_DIR / "pid"
    if LOCK_DIR.is_dir() and pid_path.is_file():
        raw = pid_path.read_text(encoding="utf-8").strip()
    elif LOCK_DIR.is_file():
        raw = LOCK_DIR.read_text(encoding="utf-8").strip()
    else:
        return 0
    try:
        return int(raw)
    except ValueError:
        return 0


def _clear_lock_path() -> None:
    if LOCK_DIR.is_dir():
        shutil.rmtree(LOCK_DIR, ignore_errors=True)
    elif LOCK_DIR.exists() or LOCK_DIR.is_symlink():
        LOCK_DIR.unlink(missing_ok=True)


def _try_mkdir_lock() -> bool:
    try:
        LOCK_DIR.mkdir()
        return True
    except FileExistsError:
        return False


def acquire_lock(*, force: bool = False) -> None:
    DEFAULT_TEMP_DIR.mkdir(parents=True, exist_ok=True)
    # Legacy plain-file lock → clear after handling live/stale pid.
    if LOCK_DIR.is_file():
        pid = _read_lock_pid()
        if pid and pid != os.getpid() and _pid_alive(pid):
            if not force and _ask_console_restart(pid):
                force = True
            if force:
                log(f"Force-restart: taking over from autopilot pid {pid}")
                force_takeover_pipeline(lock_pid=pid)
            else:
                log(
                    f"ERROR: another publish_all may be running "
                    f"(lock {LOCK_DIR}, pid {pid})\n"
                    f"  Перезапуск: ./scripts/publish_all_70mai.sh "
                    f"--force-restart --wait"
                )
                raise SystemExit(1)
        elif pid and not _pid_alive(pid):
            log(f"Removing stale autopilot lock (pid {pid} not running)")
        LOCK_DIR.unlink(missing_ok=True)

    if _try_mkdir_lock():
        (LOCK_DIR / "pid").write_text(str(os.getpid()), encoding="utf-8")
        return

    pid = _read_lock_pid()
    if pid and pid != os.getpid() and _pid_alive(pid):
        if not force and _ask_console_restart(pid):
            force = True
        if force:
            log(f"Force-restart: taking over from autopilot pid {pid}")
            force_takeover_pipeline(lock_pid=pid)
        else:
            log(
                f"ERROR: another publish_all may be running "
                f"(lock {LOCK_DIR}, pid {pid})\n"
                f"  Перезапуск: ./scripts/publish_all_70mai.sh "
                f"--force-restart --wait"
            )
            raise SystemExit(1)
    elif pid and not _pid_alive(pid):
        log(f"Removing stale autopilot lock (pid {pid} not running)")
    _clear_lock_path()
    if not _try_mkdir_lock():
        log(f"ERROR: could not acquire autopilot lock {LOCK_DIR}")
        raise SystemExit(1)
    (LOCK_DIR / "pid").write_text(str(os.getpid()), encoding="utf-8")


def release_lock() -> None:
    _clear_lock_path()


def append_log(path: Path, header: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"\n{'=' * 60}\n")
        handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {header}\n")
        handle.write(f"{'=' * 60}\n")


def run_step(
    cmd: list[str],
    *,
    log_path: Path,
    dry_run: bool,
    control: bool = False,
    temp_dir: Path | None = None,
    record_type: str = "",
    chunk_index: int | None = None,
) -> int:
    append_log(log_path, " ".join(cmd))
    log(f"\n>>> {' '.join(cmd)}")
    trace_path = log_path.with_name("perf_trace.jsonl")
    stage = Path(cmd[1]).stem if len(cmd) > 1 else "subprocess"
    if dry_run:
        log("(dry-run — skipped)")
        return 0
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    lib_dir = str(Path(__file__).resolve().parent)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = lib_dir if not existing else f"{lib_dir}:{existing}"
    with log_path.open("a", encoding="utf-8") as handle:
        proc = subprocess.Popen(
            cmd,
            stdout=handle,
            stderr=subprocess.STDOUT,
            env=env,
        )
        started = time.monotonic()
        append_trace(
            trace_path,
            {
                "event": "stage_start",
                "stage": stage,
                "record_type": record_type,
                "chunk_index": chunk_index,
                "pid": proc.pid,
            },
        )
        sampler = HostSampler(trace_path, root_pid=proc.pid, disk_path=Path.cwd())
        sampler.start()
        result = None
        try:
            if not control or temp_dir is None:
                result = int(proc.wait())
            while result is None and proc.poll() is None:
                ctrl = peek_control(temp_dir)
                cmd_name = str(ctrl.get("command") or "")
                if cmd_name == "stop":
                    consume_control(temp_dir)
                    _terminate_subprocess(proc)
                    result = EXIT_USER_STOP
                    break
                if cmd_name == "skip" and chunk_index is not None:
                    if control_targets_chunk(
                        ctrl, record_type=record_type, chunk_index=chunk_index
                    ):
                        consume_control(temp_dir)
                        defer_chunk(
                            temp_dir, record_type=record_type, chunk_index=chunk_index
                        )
                        _terminate_subprocess(proc)
                        log(
                            f"  Skip chunk {chunk_index} ({record_type}) — "
                            "deferred to next Autopilot run"
                        )
                        result = EXIT_SKIP_CHUNK
                        break
                if cmd_name == "repair":
                    consume_control(temp_dir)
                    _terminate_subprocess(proc)
                    log(f"  Repair requested — retry chunk {chunk_index}")
                    result = EXIT_REPAIR_RETRY
                    break
                time.sleep(0.5)
            if result is None:
                result = int(proc.returncode or 0)
            return result
        finally:
            sampler.stop()
            append_trace(
                trace_path,
                {
                    "event": "stage_end",
                    "stage": stage,
                    "record_type": record_type,
                    "chunk_index": chunk_index,
                    "pid": proc.pid,
                    "returncode": result,
                    "elapsed_sec": round(time.monotonic() - started, 3),
                },
            )


def _terminate_subprocess(proc: subprocess.Popen[str]) -> None:
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait(timeout=3)


def build_import_cmd(
    python: str,
    source: Path,
    record_type: str,
    video_dir: Path,
    chunk,
    *,
    session_gap: float,
    state_on_sd: bool,
    temp_dir: Path,
    min_free_gb: float = 20.0,
) -> list[str]:
    from runtime_config import import_settings

    imp = import_settings(force=True)
    cmd = [
        python,
        "lib/import_70mai.py",
        "--source",
        str(source),
        "--types",
        record_type,
        "--output",
        str(video_dir),
        "--min-free-gb",
        str(min_free_gb),
        "--gap-seconds",
        str(imp.get("gap_seconds") or session_gap),
        "--chunk-minutes",
        str(imp.get("chunk_minutes") or IMPORT_CHUNK_MINUTES),
        "--chunk-clips",
        str(int(imp.get("chunk_clips") or 10)),
        "--stage-batch-clips",
        str(int(imp.get("stage_batch_clips") or 10)),
        "--merge-workers",
        str(int(imp.get("merge_workers") or 1)),
    ]
    if record_type not in SINGLE_VIDEO_TYPES:
        range_end = chunk.end + timedelta(seconds=1)
        cmd.extend(
            [
                "--from",
                chunk.start.strftime("%Y-%m-%d %H:%M:%S"),
                "--to",
                range_end.strftime("%Y-%m-%d %H:%M:%S"),
            ]
        )
    if state_on_sd:
        cmd.extend(["--state-on-sd", "--skip-inventory-refresh"])
    cmd.extend(["--status-dir", str(temp_dir)])
    return cmd


def run_import_with_retries(
    chunk,
    *,
    python: str,
    source: Path,
    record_type: str,
    video_dir: Path,
    session_gap: float,
    state_on_sd: bool,
    temp_dir: Path,
    log_path: Path,
    dry_run: bool,
    repair: str,
    force_import: bool,
    repair_store,
    control: bool = False,
    min_free_gb: float = 20.0,
) -> int:
    from publish_70mai import free_disk_gb

    free = free_disk_gb(video_dir)
    if min_free_gb > 0 and free < min_free_gb:
        log(
            f"Import blocked by disk reserve: {free:.1f} GB free < "
            f"{min_free_gb:g} GB required on {video_dir}"
        )
        return 1
    import_cmd = build_import_cmd(
        python,
        source,
        record_type,
        video_dir,
        chunk,
        session_gap=session_gap,
        state_on_sd=state_on_sd,
        temp_dir=temp_dir,
        min_free_gb=min_free_gb,
    )
    log(
        "  Import: SD→SSD stage, then concat "
        f"(window only for {record_type})"
        + (" [repair rebuild]" if force_import else "")
    )
    ec = 0
    for import_attempt in range(1, IMPORT_MERGE_RETRY_MAX + 1):
        if force_import and import_attempt > 1:
            log(
                f"[repair] retry import "
                f"({import_attempt}/{IMPORT_MERGE_RETRY_MAX})"
            )
            from pipeline_repair import diagnose_and_repair

            diagnose_and_repair(
                source,
                video_dir,
                chunk,
                temp_dir=temp_dir,
                import_store=repair_store if state_on_sd else None,
                uploaded=False,
                mode=repair,
            )
        ec = run_step(
            import_cmd,
            log_path=log_path,
            dry_run=dry_run,
            control=control,
            temp_dir=temp_dir,
            record_type=record_type,
            chunk_index=chunk.index,
        )
        if ec in (EXIT_USER_STOP, EXIT_SKIP_CHUNK):
            return ec
        if ec == 0:
            break
        if ec == EXIT_MERGE_NEEDS_USER:
            log(
                "Import stopped: merge short ×3 — "
                "нужен выбор пользователя "
                "[i]=ignore / [r]=retry. "
                "Запусти в интерактивном терминале "
                "(хорошие _part_* сохранены)."
            )
            return ec
        if import_attempt < IMPORT_MERGE_RETRY_MAX:
            log(
                f"Import had merge failure(s) — auto-retry "
                f"{import_attempt + 1}/{IMPORT_MERGE_RETRY_MAX} "
                f"in {IMPORT_MERGE_RETRY_DELAY_SEC}s…"
            )
            time.sleep(IMPORT_MERGE_RETRY_DELAY_SEC)
    return ec


@dataclass
class PrefetchImportHandle:
    """Background import of the next ~2h window while current chunk uploads."""

    chunk: Any
    record_type: str
    during_chunk: int
    _thread: threading.Thread | None = field(default=None, repr=False)
    result: int = 0
    error: str = ""

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, runner: Callable[[], int]) -> None:
        def _run() -> None:
            try:
                self.result = int(runner())
            except Exception as exc:  # noqa: BLE001 — surface to join()
                self.result = 1
                self.error = str(exc)
                log(f"[prefetch] import chunk {self.chunk.index} failed: {exc}")

        self._thread = threading.Thread(
            target=_run,
            name=f"prefetch-import-{self.record_type}-{self.chunk.index}",
            daemon=True,
        )
        self._thread.start()
        log(
            f"[prefetch] import chunk {self.chunk.index} [{self.record_type}] "
            f"∥ upload chunk {self.during_chunk}"
        )

    def join(self) -> int:
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        if self.error and self.result == 0:
            self.result = 1
        if self.result == 0:
            log(
                f"[prefetch] import chunk {self.chunk.index} "
                f"[{self.record_type}] ready"
            )
        elif self.result not in (EXIT_USER_STOP, EXIT_SKIP_CHUNK):
            log(
                f"[prefetch] import chunk {self.chunk.index} "
                f"exit {self.result} — sync import will retry if needed"
            )
        return self.result


def _part_ready_for_upload(path: Path, *, min_bytes: int = 1_000_000) -> bool:
    try:
        return path.is_file() and path.stat().st_size >= min_bytes
    except OSError:
        return False


def count_pending_upload_parts(
    temp_dir: Path,
    types: list[str],
    chunks_by_type: dict[str, list[Any]],
    state_by_type: dict[str, dict],
) -> int:
    """Composed ``part_NN.mp4`` on disk but not yet marked uploaded in state."""
    from publish_paths import compose_part_path

    n = 0
    for rt in types:
        state = state_by_type.get(rt) or {}
        for chunk in chunks_by_type.get(rt) or []:
            if chunk_is_done(state, chunk):
                continue
            part = compose_part_path(temp_dir, rt, int(chunk.index))
            if _part_ready_for_upload(part):
                n += 1
    return n


def find_next_upload_job(
    temp_dir: Path,
    types: list[str],
    chunks_by_type: dict[str, list[Any]],
    state_by_type: dict[str, dict],
) -> tuple[str, Any] | None:
    """Earliest plan-order chunk with a ready ``part_NN.mp4`` pending YouTube."""
    from publish_paths import compose_part_path

    for rt in types:
        state = state_by_type.get(rt) or {}
        for chunk in chunks_by_type.get(rt) or []:
            if chunk_is_done(state, chunk):
                continue
            if is_chunk_deferred(
                temp_dir, record_type=rt, chunk_index=int(chunk.index)
            ):
                continue
            part = compose_part_path(temp_dir, rt, int(chunk.index))
            if _part_ready_for_upload(part):
                return rt, chunk
    return None


UPLOAD_QUEUE_SNAPSHOT = "upload_queue.json"


def upload_queue_snapshot_path(temp_dir: Path) -> Path:
    # ``temp_dir`` is already ``video/Output/.publish_tmp`` (not its parent).
    return temp_dir / UPLOAD_QUEUE_SNAPSHOT


def write_upload_queue_snapshot(
    temp_dir: Path,
    *,
    types: list[str],
    chunks_by_type: dict[str, list[Any]],
    state_by_type: dict[str, dict],
    uploading: tuple[str, int] | None = None,
    mode: str = "parallel",
    max_pending_parts: int = PENDING_PARTS_MAX,
    wait_reason: str | None = None,
) -> None:
    """Persist queue state for Dashboard (/api/status) without reloading the plan.

    ``wait_reason=None`` keeps the previous value (prep-pause must survive worker
    polls); pass ``""`` to clear.
    """
    import json

    queue = list_upload_queue(temp_dir, types, chunks_by_type, state_by_type)
    pending = len(queue)
    if wait_reason is None:
        prev = read_upload_queue_snapshot(temp_dir) or {}
        wait_reason = str(prev.get("wait_reason") or "")
    payload: dict[str, Any] = {
        "mode": mode,
        "pending": pending,
        "max_pending_parts": max_pending_parts,
        "queue": queue,
        "uploading": None,
        "wait_reason": (wait_reason or "")[:160],
        "ts": time.time(),
    }
    if uploading:
        rt, ci = uploading
        payload["uploading"] = {"record_type": rt, "chunk_index": int(ci)}
    path = upload_queue_snapshot_path(temp_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def patch_upload_queue_wait_reason(temp_dir: Path, reason: str) -> None:
    """Update only ``wait_reason`` so prep-pause shows on the Upload panel."""
    import json

    data = read_upload_queue_snapshot(temp_dir) or {
        "mode": "parallel",
        "pending": 0,
        "max_pending_parts": PENDING_PARTS_MAX,
        "queue": [],
        "uploading": None,
    }
    data["wait_reason"] = (reason or "")[:160]
    data["ts"] = time.time()
    path = upload_queue_snapshot_path(temp_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def read_upload_queue_snapshot(temp_dir: Path) -> dict[str, Any] | None:
    import json

    path = upload_queue_snapshot_path(temp_dir)
    legacy = temp_dir / ".publish_tmp" / UPLOAD_QUEUE_SNAPSHOT
    if not path.is_file() and legacy.is_file():
        path = legacy
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def list_upload_queue(
    temp_dir: Path,
    types: list[str],
    chunks_by_type: dict[str, list[Any]],
    state_by_type: dict[str, dict],
) -> list[dict[str, Any]]:
    from import_70mai import format_file_size
    from publish_paths import compose_part_path

    out: list[dict[str, Any]] = []
    for rt in types:
        state = state_by_type.get(rt) or {}
        for chunk in chunks_by_type.get(rt) or []:
            if chunk_is_done(state, chunk):
                continue
            part = compose_part_path(temp_dir, rt, int(chunk.index))
            if not _part_ready_for_upload(part):
                continue
            try:
                size_b = part.stat().st_size
            except OSError:
                size_b = 0
            out.append(
                {
                    "record_type": rt,
                    "chunk_index": int(chunk.index),
                    "part": part.name,
                    "size": format_file_size(size_b) if size_b else "—",
                    "path": str(part),
                }
            )
    return out


def resolve_max_pending_parts(
    fallback: int = PENDING_PARTS_MAX,
    *,
    cli_locked: bool | None = None,
) -> int:
    """Effective upload-queue depth (CLI lock or live ``70mai_runtime.json``)."""
    locked = (
        ("--max-pending-parts" in sys.argv)
        if cli_locked is None
        else bool(cli_locked)
    )
    limit = max(1, int(fallback))
    if locked:
        return limit
    try:
        from runtime_config import autopilot_settings

        live = autopilot_settings(force=True).get("max_pending_parts")
        if live is not None:
            return max(1, int(live))
    except Exception:
        pass
    return limit


def wait_while_upload_queue_full(
    *,
    temp_dir: Path,
    types: list[str],
    chunks_by_type: dict[str, list[Any]],
    state_loaders: dict[str, StateStore],
    check_disk: Path,
    min_free_gb: float,
    max_pending_parts: int = PENDING_PARTS_MAX,
    stop_event: threading.Event | None = None,
) -> int:
    """Block prep while too many parts wait upload or disk is low. Returns exit code or 0."""
    while True:
        if stop_event is not None and stop_event.is_set():
            return EXIT_USER_STOP
        limit = resolve_max_pending_parts(max_pending_parts)
        state_by_type = {
            rt: store.load(resume=True, quiet=True) for rt, store in state_loaders.items()
        }
        pending = count_pending_upload_parts(
            temp_dir, types, chunks_by_type, state_by_type
        )
        try:
            from publish_70mai import free_disk_gb

            free = free_disk_gb(check_disk)
        except Exception:
            free = 0.0
        if pending < limit and (free >= min_free_gb or pending == 0):
            try:
                patch_upload_queue_wait_reason(temp_dir, "")
            except Exception:
                pass
            return 0
        reason = (
            f"prep ждёт upload: {pending}/{limit} part в очереди "
            f"· disk {free:.1f} GB (need {min_free_gb:g})"
        )
        log(
            f"[prep] pause: {pending} part(s) queued for YouTube "
            f"(max {limit}) · disk free "
            f"{free:.1f} GB (need {min_free_gb:g}) — waiting upload worker…"
        )
        try:
            patch_upload_queue_wait_reason(temp_dir, reason)
        except Exception:
            pass
        time.sleep(PREP_QUEUE_PAUSE_SEC)


@dataclass
class UploadQueueWorker:
    """Background YouTube uploads for ready ``part_NN.mp4`` (one at a time)."""

    temp_dir: Path
    types: list[str]
    chunks_by_type: dict[str, list[Any]]
    state_loaders: dict[str, StateStore]
    run_upload: Callable[[str, int], int]
    log_path: Path
    dry_run: bool = False
    max_pending_parts: int = PENDING_PARTS_MAX
    _thread: threading.Thread | None = field(default=None, repr=False)
    _prep_done: threading.Event = field(default_factory=threading.Event, repr=False)
    _stop: threading.Event = field(default_factory=threading.Event, repr=False)
    failed: int = 0
    last_exit: int = 0
    uploading: tuple[str, int] | None = None

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.dry_run:
            return

        def _run() -> None:
            log("[upload-queue] worker started — drains part_NN.mp4 ∥ prep")
            while not self._stop.is_set():
                state_by_type = {
                    rt: store.load(resume=True, quiet=True)
                    for rt, store in self.state_loaders.items()
                }
                write_upload_queue_snapshot(
                    self.temp_dir,
                    types=self.types,
                    chunks_by_type=self.chunks_by_type,
                    state_by_type=state_by_type,
                    uploading=self.uploading,
                    max_pending_parts=resolve_max_pending_parts(
                        self.max_pending_parts
                    ),
                )
                job = find_next_upload_job(
                    self.temp_dir,
                    self.types,
                    self.chunks_by_type,
                    state_by_type,
                )
                if job is None:
                    if self._prep_done.is_set():
                        break
                    time.sleep(UPLOAD_QUEUE_POLL_SEC)
                    continue
                rt, chunk = job
                ci = int(chunk.index)
                self.uploading = (rt, ci)
                log(
                    f"[upload-queue] chunk {ci} [{rt}] "
                    f"({getattr(chunk, 'trip_labels', '')}) — upload-only"
                )
                ec = int(self.run_upload(rt, ci))
                self.last_exit = ec
                self.uploading = None
                if ec in (EXIT_USER_STOP, EXIT_SKIP_CHUNK):
                    self.failed = ec
                    break
                st = self.state_loaders[rt].load(resume=True, quiet=True)
                if chunk_is_done(st, chunk):
                    log(f"[upload-queue] chunk {ci} [{rt}] — on YouTube")
                    continue
                if ec != 0:
                    self.failed = 1
                    log(
                        f"[upload-queue] chunk {ci} [{rt}] exit {ec} — "
                        f"retry in {int(UPLOAD_QUEUE_POLL_SEC)}s"
                    )
                else:
                    self.failed = 1
                    log(
                        f"[upload-queue] chunk {ci} [{rt}] not in state — "
                        "retry upload"
                    )
                time.sleep(UPLOAD_QUEUE_POLL_SEC)
            log("[upload-queue] worker stopped")

        self._thread = threading.Thread(
            target=_run,
            name="upload-queue-worker",
            daemon=True,
        )
        self._thread.start()

    def finish_prep(self) -> None:
        self._prep_done.set()

    def stop(self) -> None:
        self._stop.set()

    def join(self) -> int:
        self.finish_prep()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        return int(self.failed or 0)


def next_pending_chunk(
    chunks: list[Any],
    *,
    after_index: int,
    state: dict,
    temp_dir: Path,
    record_type: str,
) -> Any | None:
    """Next not-uploaded / not-deferred chunk after *after_index* (same type list)."""
    for chunk in chunks:
        if int(getattr(chunk, "index", 0) or 0) <= int(after_index):
            continue
        if chunk_is_done(state, chunk):
            continue
        if is_chunk_deferred(
            temp_dir, record_type=record_type, chunk_index=int(chunk.index)
        ):
            continue
        return chunk
    return None


def load_merged_publish_state(
    source: Path,
    types: list[str],
    temp_dir: Path,
    *,
    state_on_sd: bool,
    quiet: bool = False,
) -> dict:
    """Combine trip_parts from per-type publish state files."""
    merged: dict = {"trip_parts": [], "parts": []}
    for record_type in types:
        store = StateStore(source, temp_dir, record_type, state_on_sd=state_on_sd)
        state = store.load(resume=True, quiet=quiet)
        merged["trip_parts"].extend(state.get("trip_parts", []))
        merged["parts"].extend(state.get("parts", []))
        if state.get("playlist_id") and not merged.get("playlist_id"):
            merged["playlist_id"] = state["playlist_id"]
    return merged


def aggregate_plan(
    source: Path,
    types: list[str],
    temp_dir: Path,
    *,
    state_on_sd: bool,
    ffprobe: str,
    chunk_minutes: float,
    session_gap: float,
) -> tuple[list, list, dict[str, float], int, int]:
    all_trips: list = []
    all_chunks: list = []
    dur_by_type: dict[str, float] = {}
    total = 0
    pending = 0
    for record_type in types:
        store = StateStore(source, temp_dir, record_type, state_on_sd=state_on_sd)
        state = store.load(resume=True)
        trips, chunks, dur, type_total, type_pending = pending_trips(
            source,
            [record_type],
            state,
            ffprobe=ffprobe,
            chunk_minutes=chunk_minutes,
            session_gap=session_gap,
            state_store=store,
        )
        all_trips.extend(trips)
        all_chunks.extend(chunks)
        dur_by_type.update(dur)
        total += type_total
        pending += type_pending
    return all_trips, all_chunks, dur_by_type, total, pending


def chunk_is_done(state: dict, chunk) -> bool:
    """True if this ~2h chunk was already uploaded (chunk state or all trips)."""
    if chunk_uploaded(state, chunk.record_type, chunk.index, chunk=chunk):
        return True
    if not chunk.trips:
        return False
    return all(
        trip_uploaded(
            state, chunk.record_type, chunk.index, trip_idx, chunk=chunk
        )
        for trip_idx, _ in enumerate(chunk.trips, start=1)
    )


def chunk_merges_ready(
    video_dir: Path,
    chunk,
    *,
    min_coverage: float = 0.98,
) -> bool:
    """True when Front+Back merged files on SSD already cover every trip in chunk.

    Reuses existing NO_/PA_/EV_ merges — no SD re-copy for that window.
    Uses ffprobe (probe=True) so short Parking/Event merges are not false-ready.
    """
    from compose_70mai import plan_segments, scan_merged_clips
    from plan_estimate import SINGLE_VIDEO_TYPES

    record_type = chunk.record_type
    front = scan_merged_clips(
        video_dir, "Front", record_type=record_type, probe=True
    )
    back = scan_merged_clips(
        video_dir, "Back", record_type=record_type, probe=True
    )
    if not front or not back:
        return False
    timeline_ok = False
    front_entries: list | None = None
    back_entries: list | None = None
    try:
        from clip_timeline import load_manifest
        from clip_timeline import merges_timeline_ready

        timeline_ok = merges_timeline_ready(video_dir, record_type)[0]
        if timeline_ok:
            front_entries = []
            back_entries = []
            for clip in front:
                manifest = load_manifest(clip.path)
                if manifest is not None:
                    front_entries.extend(manifest.clips)
            for clip in back:
                manifest = load_manifest(clip.path)
                if manifest is not None:
                    back_entries.extend(manifest.clips)
    except Exception:
        timeline_ok = False
    for trip in chunk.trips:
        if timeline_ok and front_entries is not None and back_entries is not None:
            if record_type in SINGLE_VIDEO_TYPES:
                from clip_timeline import build_slots, timeline_duration

                slots = build_slots(front_entries, back_entries, mode="slot")
                slot_dur = timeline_duration(slots)
                if slot_dur < trip.duration_sec * min_coverage:
                    return False
                continue
            # Same metric as compose_2cam: aligned wall-window duration vs plan.
            from compose_2cam_70mai import build_aligned_lanes

            aligned = build_aligned_lanes(
                video_dir,
                wall_start=trip.start,
                duration=trip.duration_sec,
                record_type=record_type,
                wall_end=trip.end,
            )
            if aligned is None:
                return False
            aligned_total = float(aligned[2])
            if aligned_total + 0.5 < trip.duration_sec * min_coverage:
                return False
            continue
        try:
            fs = plan_segments(front, trip.start, trip.duration_sec, 0.0)
            bs = plan_segments(back, trip.start, trip.duration_sec, 0.0)
        except (ValueError, OSError, RuntimeError):
            return False
        if not fs or not bs:
            return False
        front_cov = sum(getattr(seg, "duration", 0.0) or 0.0 for seg in fs)
        back_cov = sum(getattr(seg, "duration", 0.0) or 0.0 for seg in bs)
        need = trip.duration_sec * min_coverage
        if front_cov < need or back_cov < need:
            return False
    return True


def _window_merges_ready(
    video_dir: Path,
    chunk,
    *,
    start: datetime,
    end: datetime,
    duration_sec: float,
) -> bool:
    from plan_estimate import ChunkPlan, Trip

    trip = Trip(
        record_type=chunk.record_type,
        index=1,
        start=start,
        end=end,
        clip_count=0,
        duration_sec=duration_sec,
    )
    mini = ChunkPlan(chunk.record_type, chunk.index, (trip,))
    return chunk_merges_ready(video_dir, mini)


def run_disk_slice_chunk_pipeline(
    chunk,
    *,
    python: str,
    source: Path,
    record_type: str,
    video_dir: Path,
    temp_dir: Path,
    session_gap: float,
    state_on_sd: bool,
    log_path: Path,
    dry_run: bool,
    repair: str,
    control: bool,
    min_free_gb: float,
    publish_state: dict | None,
    build_publish_cmd: Callable[..., list[str]],
    run_step_fn: Callable[..., int],
) -> int:
    """Import → compose → prune per wall-clock slice; finalize one part_NN."""
    from import_70mai import DiskSpaceReserveError, wait_for_disk_reserve
    from publish_70mai import (
        free_disk_gb,
        preflight_free_disk,
        prune_merge_stages,
        prune_merged_for_trip,
    )
    from trip_slices import (
        SOURCE_GB_PER_MIN_2CAM,
        import_window_for_slice,
        log_slice_plan,
        min_free_gb_for_shortest_slice,
        plan_disk_slices,
        save_slice_plan,
    )

    if len(chunk.trips) != 1:
        log("  [slice] internal error: expected exactly one trip in chunk")
        return 1
    trip = chunk.trips[0]
    free_gb = free_disk_gb(video_dir)
    need = min_free_gb_for_shortest_slice(min_free_gb)
    if free_gb < need:
        log(
            f"  [slice] insufficient disk: {free_gb:.1f} GB free, "
            f"need ≥{need:.1f} GB for one {20:.0f}-min slice "
            f"(reserve {min_free_gb:g} GB) — free Docker/cache or use larger disk"
        )
        return 1

    preflight_free_disk(
        video_dir,
        temp_dir,
        record_type=record_type,
        window_start=chunk.start,
        window_end=chunk.end,
        chunk_index=chunk.index,
        state=publish_state,
    )
    slices = plan_disk_slices(trip, free_gb=free_gb, min_free_gb=min_free_gb)
    save_slice_plan(temp_dir, record_type, chunk.index, trip_index=1, slices=slices)
    log_slice_plan(slices, free_gb=free_gb, min_free_gb=min_free_gb)

    for sl in slices:
        pending_bytes = int(sl.duration_sec / 60.0 * SOURCE_GB_PER_MIN_2CAM * 1_000_000_000)
        try:
            wait_for_disk_reserve(
                video_dir,
                copy_bytes=pending_bytes,
                min_free_gb=min_free_gb,
                pending_merge_bytes=pending_bytes // 2,
            )
        except DiskSpaceReserveError as exc:
            log(f"  [slice] {exc}")
            return 1

        iw = import_window_for_slice(chunk, trip, sl)
        if not _window_merges_ready(
            video_dir,
            chunk,
            start=sl.start,
            end=sl.end,
            duration_sec=sl.duration_sec,
        ):
            ec = run_import_with_retries(
                iw,
                python=python,
                source=source,
                record_type=record_type,
                video_dir=video_dir,
                session_gap=session_gap,
                state_on_sd=state_on_sd,
                temp_dir=temp_dir,
                log_path=log_path,
                dry_run=dry_run,
                repair=repair,
                force_import=True,
                repair_store=None,
                control=control,
                min_free_gb=min_free_gb,
            )
            if ec != 0:
                return ec

        ec = run_step_fn(
            build_publish_cmd(
                record_type, int(chunk.index), "--compose-only", "--disk-slice", str(sl.index)
            ),
            log_path=log_path,
            dry_run=dry_run,
            control=control,
            temp_dir=temp_dir,
            record_type=record_type,
            chunk_index=chunk.index,
        )
        if ec != 0:
            return ec
        if not dry_run:
            prune_merged_for_trip(
                video_dir, record_type, sl.start, sl.end
            )
            prune_merge_stages(video_dir, record_type)

    return run_step_fn(
        build_publish_cmd(
            record_type, int(chunk.index), "--compose-only", "--disk-slice-finalize"
        ),
        log_path=log_path,
        dry_run=dry_run,
        control=control,
        temp_dir=temp_dir,
        record_type=record_type,
        chunk_index=chunk.index,
    )


def pending_trips(
    source: Path,
    types: list[str],
    state: dict,
    *,
    ffprobe: str,
    chunk_minutes: float,
    session_gap: float,
    state_store: StateStore | None = None,
) -> tuple[list, list, dict[str, float], int, int]:
    trips, chunks, dur_by_type = build_plan(
        source,
        types,
        chunk_minutes=chunk_minutes,
        chunk_mode="trips",
        session_gap=session_gap,
        ffprobe=ffprobe,
    )
    reasons = prune_stale_parts_for_plan(state, chunks)
    if reasons:
        log(
            f"Publish state mismatch: {len(reasons)} row(s) on SD marked "
            "uploaded but wall_start differs — re-queued"
        )
        for reason in reasons:
            log(f"  Stale publish state: dropped {reason}")
        if state_store is not None:
            state_store.save(state)
    # Count pending *chunks* (one YouTube video each, ~target chunk_minutes).
    total = len(chunks)
    pending = sum(1 for chunk in chunks if not chunk_is_done(state, chunk))
    return trips, chunks, dur_by_type, total, pending


def auto_title(trips: list) -> str:
    if trips:
        return f"70mai {trips[0].start:%Y-%m-%d}"
    return f"70mai {datetime.now():%Y-%m-%d}"


def format_gb(n_bytes: int) -> str:
    return f"{n_bytes / (1024**3):.1f} GB"


def autopilot_disk_usage(
    video_dir: Path,
    temp_dir: Path,
    types: list[str] | None = None,
) -> dict[str, int]:
    """Bytes used by autopilot video intermediates (freed as trips finish / prune).

    Counts only video files (*.mp4 / *.MP4): merged under video_dir and
    composed trips under temp_dir/chunk_*.
    """
    types = types or ["Normal", "Event", "Parking"]
    merged = 0
    for record_type in types:
        for cam in ("Front", "Back"):
            merged += video_files_size_bytes(video_dir / record_type / cam)
    composed = 0
    if temp_dir.is_dir():
        from publish_paths import iter_compose_video_roots

        for root in iter_compose_video_roots(temp_dir):
            composed += video_files_size_bytes(root)
    return {
        "merged": merged,
        "composed": composed,
        "total": merged + composed,
    }


def video_files_size_bytes(path: Path) -> int:
    """Sum size of *.mp4 / *.MP4 under path (non-video files ignored)."""
    total = 0
    if not path.is_dir():
        return 0
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                if not name.lower().endswith(".mp4"):
                    continue
                try:
                    total += (Path(root) / name).stat().st_size
                except OSError:
                    pass
    except OSError:
        return 0
    return total


def dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.is_dir():
        return 0
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += (Path(root) / name).stat().st_size
                except OSError:
                    pass
    except OSError:
        return 0
    return total


def print_plan_summary(
    chunks: list,
    *,
    total_trips: int,
    pending: int,
    state_paths: list[Path],
    inventory_summary: Path | None = None,
    check_disk: Path = Path("."),
    min_free_gb: float = 20.0,
    video_dir: Path = Path("video/Output"),
    temp_dir: Path = Path("video/Output/.publish_tmp"),
    types: list[str] | None = None,
    chunk_minutes: float = 120.0,
) -> None:
    from publish_70mai import free_disk_gb

    free = free_disk_gb(check_disk)
    usage = autopilot_disk_usage(video_dir, temp_dir, types=types)
    log("")
    log("=== Autopilot plan ===")
    if state_paths:
        names = ", ".join(p.name for p in state_paths)
        log(f"  State: {names}")
    if inventory_summary is not None:
        log(f"  Card inventory: {inventory_summary}")
    log(
        f"  Videos (~{chunk_minutes:g} min target): "
        f"{total_trips} total, {pending} pending upload"
    )
    log(
        f"  Disk free: {free:.1f} GB "
        f"(reserve {min_free_gb:g} GB"
        + (", OK)" if free >= min_free_gb else ", LOW — prune/wait before compose)")
    )
    log(
        f"  Autopilot video: {format_gb(usage['total'])} "
        f"(merged {format_gb(usage['merged'])}, "
        f"compose tmp {format_gb(usage['composed'])}) "
        "— freed after each ролик uploads (import→compose→YouTube→prune)"
    )
    for chunk in chunks:
        if chunk.record_type in SINGLE_VIDEO_TYPES:
            label = (
                "all events → 1 video"
                if chunk.record_type == "Event"
                else "all parking → 1 video"
            )
        else:
            label = chunk.trip_labels
        log(
            f"  [{chunk.record_type}] chunk {chunk.index}: {label} "
            f"({chunk.duration_sec / 60:.0f} min, ~{chunk.est_mb:.0f} MB est.)"
        )
    quota_note = format_youtube_quota_note(
        pending, temp_dir / "youtube_upload.diag.jsonl"
    )
    if quota_note:
        log(quota_note)
    log("")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Autopilot: SD → import → compose → YouTube → delete",
    )
    parser.add_argument(
        "--source",
        type=Path,
        help="SD card path (auto-detect /Volumes if omitted)",
    )
    parser.add_argument(
        "--wait",
        action="store_true",
        help="Wait until 70mai SD card is inserted",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="After finishing, wait for SD again (daemon-style)",
    )
    parser.add_argument(
        "--types",
        nargs="+",
        default=DEFAULT_TYPES,
        choices=["Normal", "Event", "Parking"],
        metavar="TYPE",
        help="Record types to process (default: Normal Event — Event/Parking = one merged YouTube video each)",
    )
    parser.add_argument("--title", default="", help="YouTube base title (auto from SD date)")
    parser.add_argument("--video-dir", type=Path, default=DEFAULT_VIDEO_DIR)
    parser.add_argument("--temp-dir", type=Path, default=DEFAULT_TEMP_DIR)
    parser.add_argument("--chunk-minutes", type=float, default=120.0)
    parser.add_argument("--session-gap", type=float, default=DEFAULT_SESSION_GAP)
    parser.add_argument("--skip-import", action="store_true", help="Skip import/merge step")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--no-state-on-sd",
        action="store_true",
        help="Keep upload state only on host, not on SD card",
    )
    parser.add_argument(
        "--no-auth-on-sd",
        action="store_true",
        help="Keep YouTube OAuth only on host (~/.config/70mai/)",
    )
    parser.add_argument(
        "--log",
        type=Path,
        default=DEFAULT_LOG,
        help="Master log file (append)",
    )
    parser.add_argument(
        "--force-restart",
        "--restart",
        action="store_true",
        help=(
            "Kill previous autopilot / import / ffmpeg and take the lock "
            "(console restart or watchdog)"
        ),
    )
    parser.add_argument(
        "--profile",
        default="balanced",
        help="Compose profile: balanced | draft | quality | hevc | youtube (default: from 70mai_runtime.json)",
    )
    parser.add_argument(
        "--privacy",
        choices=("private", "unlisted", "public"),
        default=None,
        help="YouTube privacy (default: from 70mai_runtime.json; unlisted allows clip-list comments)",
    )
    parser.add_argument(
        "--prune-merged",
        choices=("off", "after-compose", "after-upload"),
        default="after-compose",
        help=(
            "Delete 10-min merges once used in the ~2h compose "
            "(default: after-compose — free disk before upload; "
            "after-upload = wait until YouTube confirms)"
        ),
    )
    parser.add_argument(
        "--min-free-gb",
        type=float,
        default=10.0,
        metavar="GB",
        help=(
            "Disk reserve on the output volume (default: 10; "
            "hot-reloaded from 70mai_runtime.json unless set on CLI). "
            "Import aborts if free space would breach it; "
            "compose waits/prunes then retries"
        ),
    )
    parser.add_argument(
        "--no-dashboard",
        action="store_true",
        help="Disable live TTY progress table",
    )
    parser.add_argument(
        "--upload-chunk-mb",
        type=int,
        default=None,
        metavar="MB",
        help="YouTube upload chunk in MB (default: 256; 0 = whole file)",
    )
    parser.add_argument(
        "--no-overlap",
        action="store_true",
        help=(
            "Sequential compose then upload per chunk (default: separate upload "
            "queue ∥ prep)"
        ),
    )
    parser.add_argument(
        "--max-pending-parts",
        type=int,
        default=PENDING_PARTS_MAX,
        metavar="N",
        help=(
            "Max unfinished part_NN.mp4 on disk before compose pauses "
            f"(import/copy still runs; default: {PENDING_PARTS_MAX}; "
            "hot-reloaded from 70mai_runtime.json unless set on CLI)"
        ),
    )
    parser.add_argument(
        "--repair",
        choices=("auto", "diagnose", "off"),
        default="auto",
        help=(
            "Self-heal short/stale Parking/Event merges before compose "
            "(default: auto; diagnose = log only; off = legacy)"
        ),
    )
    parser.add_argument(
        "--no-prefetch-import",
        action="store_true",
        help="Не стартовать import следующего ролика параллельно upload текущего",
    )
    parser.add_argument(
        "--control",
        action="store_true",
        help="Poll autopilot_control.json for Stop/Skip/Repair (web Dashboard)",
    )
    args = parser.parse_args()

    from runtime_config import autopilot_settings

    if "--profile" not in sys.argv:
        args.profile = str(autopilot_settings(force=True).get("profile") or args.profile)
    if args.privacy is None:
        args.privacy = str(autopilot_settings(force=True).get("privacy") or "unlisted")
    if "--min-free-gb" not in sys.argv:
        live_free = autopilot_settings(force=True).get("min_free_gb")
        if live_free is not None:
            args.min_free_gb = float(live_free)
    if "--max-pending-parts" not in sys.argv:
        live_pending = autopilot_settings(force=True).get("max_pending_parts")
        if live_pending is not None:
            args.max_pending_parts = max(1, int(live_pending))
    else:
        args.max_pending_parts = max(1, int(args.max_pending_parts))

    from project_env import ensure_venv_python

    ensure_venv_python()
    python = sys.executable
    last_sd_source: Path | None = None

    def run_once() -> int:
        nonlocal last_sd_source
        if args.wait or args.source is None:
            if args.wait:
                source = wait_for_sd()
            else:
                source = find_sd_card()
                if source is None:
                    log("No 70mai SD card found. Insert card or use --wait.")
                    return 1
        else:
            source = args.source.resolve()
            if not source.is_dir():
                log(f"Source not found: {source}")
                return 1

        if last_sd_source is not None and source != last_sd_source:
            log(f"SD card changed: {last_sd_source} → {source}")
        last_sd_source = source

        if not args.dry_run:
            from import_70mai import remove_legacy_bad_clips_on_sd

            remove_legacy_bad_clips_on_sd(source)

        ffprobe = shutil.which("ffprobe")
        if not ffprobe and not args.dry_run:
            log("ffprobe not found")
            return 1

        auth_label = "_".join(args.types)
        state_on_sd = not args.no_state_on_sd
        auth_on_sd = not args.no_auth_on_sd
        log(
            f"Autopilot: types={', '.join(args.types)} "
            "(Event = merge all → one YouTube upload) "
            f"repair={args.repair}"
        )
        try:
            from card_identity import refresh_card_identity
            from publish_state import get_or_create_card_id

            refresh_card_identity(
                source,
                get_or_create_card_id(source, create=not args.dry_run),
                local_dir=args.temp_dir,
                video_dir=args.video_dir,
                types=args.types,
            )
        except OSError as exc:
            log(f"Warning: card identity refresh failed ({exc})")
        try:
            creds, token = AuthStore.ensure_ready(
                source,
                auth_label,
                auth_on_sd=auth_on_sd,
                state_on_sd=state_on_sd,
                types=args.types,
                dry_run=args.dry_run,
            )
        except (FileNotFoundError, RuntimeError) as exc:
            log(str(exc))
            return 1

        import_label = "_".join(args.types)
        trips, chunks, dur_by_type, total, pending = aggregate_plan(
            source,
            args.types,
            args.temp_dir,
            state_on_sd=state_on_sd,
            ffprobe=ffprobe or "ffprobe",
            chunk_minutes=args.chunk_minutes,
            session_gap=args.session_gap,
        )
        if not args.dry_run:
            from plan_estimate import save_autopilot_plan

            save_autopilot_plan(
                args.temp_dir,
                source=source,
                types=args.types,
                chunks=chunks,
                chunk_minutes=args.chunk_minutes,
                session_gap=args.session_gap,
            )
        if pending == 0:
            log("All trips/events already uploaded — nothing to do.")
            try:
                from autopilot_dashboard import write_status

                write_status(
                    args.temp_dir,
                    record_type=args.types[0] if args.types else "Normal",
                    chunk_index=1,
                    trip_index=1,
                    phase="done",
                    detail="все ролики залиты — нечего загружать",
                    percent=100.0,
                )
            except Exception:
                pass
            if not args.dry_run and args.prune_merged != "off":
                from publish_70mai import cleanup_after_successful_uploads

                cleanup_after_successful_uploads(
                    video_dir=args.video_dir,
                    temp_dir=args.temp_dir,
                    state=load_merged_publish_state(
                        source,
                        args.types,
                        args.temp_dir,
                        state_on_sd=state_on_sd,
                        quiet=True,
                    ),
                    chunks=chunks,
                    types=args.types,
                    prune_merged=True,
                )
            return 0

        import_store = None
        inventory_summary = None
        if state_on_sd and not args.dry_run:
            from import_state import ImportStateStore, sd_summary_path

            import_store = ImportStateStore(
                source,
                import_label,
                state_on_sd=True,
                local_dir=args.temp_dir,
                chunk_minutes=IMPORT_CHUNK_MINUTES,
                gap_seconds=args.session_gap,
            )
            import_store.save_inventory_from_plan(
                types=args.types,
                trips=trips,
                chunks=chunks,
                dur_by_type=dur_by_type,
                publish_state=load_merged_publish_state(
                    source,
                    args.types,
                    args.temp_dir,
                    state_on_sd=state_on_sd,
                ),
            )
            inventory_summary = sd_summary_path(source)

        state_paths = [
            StateStore(source, args.temp_dir, rt, state_on_sd=state_on_sd).primary_path
            for rt in args.types
        ]
        print_plan_summary(
            chunks,
            total_trips=total,
            pending=pending,
            state_paths=state_paths,
            inventory_summary=inventory_summary,
            check_disk=Path("."),
            min_free_gb=args.min_free_gb,
            video_dir=args.video_dir,
            temp_dir=args.temp_dir,
            types=args.types,
            chunk_minutes=args.chunk_minutes,
        )

        from autopilot_dashboard import Dashboard, write_status

        merged_state = load_merged_publish_state(
            source, args.types, args.temp_dir, state_on_sd=state_on_sd
        )
        dashboard = Dashboard.from_plan(
            chunks,
            merged_state,
            temp_dir=args.temp_dir,
            video_dir=args.video_dir,
            check_disk=Path("."),
            min_free_gb=args.min_free_gb,
            enabled=not args.no_dashboard and not args.dry_run,
            source=source,
            types=args.types,
            state_on_sd=state_on_sd,
        )
        dashboard.start()
        dashboard.render()

        from youtube_upload import (
            ensure_youtube_oauth_for_upload,
            log_oauth_reauth_help,
            oauth_needs_reauth,
        )

        yt_ok, yt_detail = ensure_youtube_oauth_for_upload(
            creds,
            token,
            interactive=not args.dry_run,
        )
        if yt_ok:
            log(f"YouTube upload ready ({yt_detail})")
        elif oauth_needs_reauth(yt_detail):
            log_oauth_reauth_help(
                token_path=token,
                credentials_path=creds,
                reason=yt_detail,
            )
            # Mark first pending trip so dashboard shows the blocker.
            for chunk in chunks:
                for trip_idx, trip in enumerate(chunk.trips, start=1):
                    if not trip_uploaded(
                        merged_state,
                        chunk.record_type,
                        chunk.index,
                        trip_idx,
                        chunk=chunk,
                    ):
                        write_status(
                            args.temp_dir,
                            record_type=chunk.record_type,
                            chunk_index=chunk.index,
                            trip_index=trip_idx,
                            phase="oauth",
                            detail="YouTube OAuth",
                            reason="oauth: invalid_grant — нужен повторный вход (см. лог)",
                        )
                        break
                else:
                    continue
                break
            dashboard.render()
            log("")
            log(
                "Autopilot остановлен: YouTube OAuth недоступен. "
                "Выполните шаги выше и перезапустите (--skip-import если import уже готов)."
            )
            return 1
        else:
            log(
                f"Warning: YouTube upload is not ready ({yt_detail}) — "
                "compose may continue, but upload may fail"
            )

        ensure_publish_slot(force=args.force_restart)

        append_log(args.log, f"publish_all start source={source} pending={pending}")
        failed = 0

        try:
            # Per-~2h chunk: prep (import→compose) ∥ upload queue on part_NN.mp4.
            chunks_by_type: dict[str, list[Any]] = {}
            state_loaders: dict[str, StateStore] = {}
            type_titles: dict[str, str] = {}
            pending_by_type: dict[str, int] = {}
            for _rt in args.types:
                _store = StateStore(
                    source, args.temp_dir, _rt, state_on_sd=state_on_sd
                )
                state_loaders[_rt] = _store
                _trips, _chunks, _, _, _pending = pending_trips(
                    source,
                    [_rt],
                    _store.load(resume=True),
                    ffprobe=ffprobe or "ffprobe",
                    chunk_minutes=args.chunk_minutes,
                    session_gap=args.session_gap,
                    state_store=_store,
                )
                chunks_by_type[_rt] = _chunks
                pending_by_type[_rt] = _pending
                if _pending > 0:
                    type_titles[_rt] = args.title or auto_title(_trips)

            def _build_publish_cmd(
                rt: str,
                chunk_index: int,
                *extra: str,
            ) -> list[str]:
                cmd = [
                    python,
                    "lib/publish_70mai.py",
                    "--source",
                    str(source),
                    "--types",
                    rt,
                    "--video-dir",
                    str(args.video_dir),
                    "--temp-dir",
                    str(args.temp_dir),
                    "--chunk-minutes",
                    str(args.chunk_minutes),
                    "--chunk",
                    str(chunk_index),
                    "--resume",
                    "--resume-upload",
                    "--continue-on-error",
                    "--state-on-sd" if state_on_sd else "--no-state-on-sd",
                    "--credentials",
                    str(creds),
                    "--token",
                    str(token),
                    "--auth-on-sd" if auth_on_sd else "--no-auth-on-sd",
                    "--title",
                    type_titles.get(rt) or args.title or "",
                    "--profile",
                    args.profile,
                    "--privacy",
                    args.privacy,
                    "--prune-merged",
                    args.prune_merged,
                    "--min-free-gb",
                    str(args.min_free_gb),
                    "--repair",
                    args.repair,
                ]
                if args.upload_chunk_mb is not None:
                    cmd.extend(["--upload-chunk-mb", str(args.upload_chunk_mb)])
                if args.no_overlap:
                    cmd.append("--no-overlap")
                cmd.extend(extra)
                return cmd

            use_upload_queue = not args.no_overlap and not args.dry_run
            upload_worker: UploadQueueWorker | None = None
            if use_upload_queue:

                def _run_upload_job(rt: str, chunk_index: int) -> int:
                    return run_step(
                        _build_publish_cmd(rt, chunk_index, "--upload-only"),
                        log_path=args.log,
                        dry_run=args.dry_run,
                        control=args.control,
                        temp_dir=args.temp_dir,
                        record_type=rt,
                        chunk_index=chunk_index,
                    )

                upload_worker = UploadQueueWorker(
                    temp_dir=args.temp_dir,
                    types=list(args.types),
                    chunks_by_type=chunks_by_type,
                    state_loaders=state_loaders,
                    run_upload=_run_upload_job,
                    log_path=args.log,
                    dry_run=args.dry_run,
                    max_pending_parts=args.max_pending_parts,
                )
                upload_worker.start()
            else:
                log("Sequential mode (--no-overlap): compose then upload per chunk")

            prefetch: PrefetchImportHandle | None = None

            for record_type in args.types:
                type_store = state_loaders[record_type]
                type_chunks = chunks_by_type[record_type]
                type_pending = pending_by_type[record_type]
                if type_pending == 0:
                    log(f"{record_type}: all uploaded, skipping")
                    continue

                log(
                    f"\n>>> {record_type}: {type_pending} pending "
                    f"~{args.chunk_minutes:g} min video(s)"
                )

                for chunk in type_chunks:
                    type_state = type_store.load(resume=True, quiet=True)

                    if chunk_is_done(type_state, chunk):
                        log(
                            f"  Skip chunk {chunk.index} "
                            f"({chunk.trip_labels}) — already uploaded"
                        )
                        continue

                    if args.control and is_chunk_deferred(
                        args.temp_dir,
                        record_type=record_type,
                        chunk_index=chunk.index,
                    ):
                        log(
                            f"  Skip chunk {chunk.index} ({record_type}) — "
                            "deferred from earlier in this run"
                        )
                        continue

                    # Finish prefetch that targeted this chunk (started during prior upload).
                    if (
                        prefetch is not None
                        and prefetch.record_type == record_type
                        and int(prefetch.chunk.index) == int(chunk.index)
                    ):
                        log(
                            f"  Waiting prefetch import chunk {chunk.index} "
                            f"(started ∥ upload {prefetch.during_chunk})…"
                        )
                        pec = prefetch.join()
                        prefetch = None
                        if pec == EXIT_USER_STOP:
                            return EXIT_USER_STOP
                        if pec == EXIT_SKIP_CHUNK:
                            break

                    repair_now = False
                    while True:
                        disk_slice_mode = False
                        if args.control:
                            ctrl_ec, repair_now_ctrl = handle_chunk_control(
                                args.temp_dir,
                                record_type=record_type,
                                chunk_index=chunk.index,
                                log=log,
                            )
                            repair_now = repair_now or repair_now_ctrl
                            if ctrl_ec == EXIT_USER_STOP:
                                return EXIT_USER_STOP
                            if ctrl_ec == EXIT_SKIP_CHUNK:
                                break

                        log("")
                        log(
                            f"=== Ролик {record_type} chunk {chunk.index}: "
                            f"{format_duration(chunk.duration_sec)} | "
                            f"{chunk.trip_labels} ==="
                        )
                        log(
                            f"  Window: {chunk.start:%Y-%m-%d %H:%M:%S} → "
                            f"{chunk.end:%Y-%m-%d %H:%M:%S}"
                        )

                        from publish_paths import compose_part_path

                        part_path = compose_part_path(
                            args.temp_dir, record_type, int(chunk.index)
                        )
                        type_state = type_store.load(resume=True, quiet=True)
                        part_pending_up = (
                            not repair_now
                            and _part_ready_for_upload(part_path)
                            and not chunk_is_done(type_state, chunk)
                        )
                        if part_pending_up and use_upload_queue:
                            log(
                                f"  {part_path.name} on disk "
                                f"({format_gb(part_path.stat().st_size)}) — "
                                "upload queue handles YouTube (∥ prep continues)"
                            )
                            break

                        if part_pending_up and not use_upload_queue:
                            log(
                                f"  Resume upload-only: {part_path.name} "
                                f"({format_gb(part_path.stat().st_size)}) "
                                "— skip import/compose"
                            )
                            if (
                                not args.no_prefetch_import
                                and not args.skip_import
                                and not args.dry_run
                            ):
                                nxt = next_pending_chunk(
                                    type_chunks,
                                    after_index=int(chunk.index),
                                    state=type_state,
                                    temp_dir=args.temp_dir,
                                    record_type=record_type,
                                )
                                if (
                                    nxt is not None
                                    and not chunk_merges_ready(
                                        args.video_dir, nxt
                                    )
                                    and (prefetch is None or not prefetch.alive)
                                ):
                                    nxt_chunk = nxt

                                    def _prefetch_resume(
                                        c=nxt_chunk, rt=record_type
                                    ) -> int:
                                        return run_import_with_retries(
                                            c,
                                            python=python,
                                            source=source,
                                            record_type=rt,
                                            video_dir=args.video_dir,
                                            session_gap=args.session_gap,
                                            state_on_sd=state_on_sd,
                                            temp_dir=args.temp_dir,
                                            log_path=args.log,
                                            dry_run=False,
                                            repair=args.repair,
                                            force_import=False,
                                            repair_store=None,
                                            control=args.control,
                                            min_free_gb=args.min_free_gb,
                                        )

                                    prefetch = PrefetchImportHandle(
                                        chunk=nxt_chunk,
                                        record_type=record_type,
                                        during_chunk=int(chunk.index),
                                    )
                                    prefetch.start(_prefetch_resume)
                            ec = run_step(
                                _build_publish_cmd(
                                    record_type, int(chunk.index), "--upload-only"
                                ),
                                log_path=args.log,
                                dry_run=args.dry_run,
                                control=args.control,
                                temp_dir=args.temp_dir,
                                record_type=record_type,
                                chunk_index=chunk.index,
                            )
                            if ec == EXIT_USER_STOP:
                                return EXIT_USER_STOP
                            if ec == EXIT_SKIP_CHUNK:
                                break
                            if ec != 0:
                                failed = 1
                                log(
                                    f"Upload [{record_type}] chunk {chunk.index} "
                                    f"finished with errors (exit {ec}) — see {args.log}"
                                )
                            type_state = type_store.load(
                                resume=True, quiet=True
                            )
                            if not chunk_is_done(type_state, chunk):
                                failed = 1
                                log(
                                    f"  Retry upload chunk {chunk.index} "
                                    "(composed file still pending YouTube)"
                                )
                                continue
                            break

                        from publish_70mai import free_disk_gb
                        from trip_slices import chunk_needs_disk_slices

                        _slice_free = free_disk_gb(args.video_dir)
                        disk_slice_mode = (
                            not args.skip_import
                            and not args.dry_run
                            and not repair_now
                            and chunk_needs_disk_slices(
                                chunk,
                                free_gb=_slice_free,
                                min_free_gb=args.min_free_gb,
                            )
                        )
                        if disk_slice_mode:
                            _slice_state = type_store.load(resume=True, quiet=True)
                            ec = run_disk_slice_chunk_pipeline(
                                chunk,
                                python=python,
                                source=source,
                                record_type=record_type,
                                video_dir=args.video_dir,
                                temp_dir=args.temp_dir,
                                session_gap=args.session_gap,
                                state_on_sd=state_on_sd,
                                log_path=args.log,
                                dry_run=args.dry_run,
                                repair=args.repair,
                                control=args.control,
                                min_free_gb=args.min_free_gb,
                                publish_state=_slice_state,
                                build_publish_cmd=_build_publish_cmd,
                                run_step_fn=run_step,
                            )
                            if ec in (EXIT_USER_STOP, EXIT_SKIP_CHUNK):
                                if ec == EXIT_USER_STOP:
                                    return EXIT_USER_STOP
                                break
                            if ec == EXIT_REPAIR_RETRY:
                                repair_now = True
                                continue
                            if ec != 0:
                                failed = 1
                                log(
                                    f"  [slice] chunk {chunk.index} failed "
                                    f"(exit {ec}) — see {args.log}"
                                )
                                break
                            if use_upload_queue:
                                part_path = compose_part_path(
                                    args.temp_dir, record_type, int(chunk.index)
                                )
                                if _part_ready_for_upload(part_path):
                                    log(
                                        f"  [slice] {part_path.name} ready — "
                                        "queued for YouTube"
                                    )
                                break
                            ec = run_step(
                                _build_publish_cmd(
                                    record_type, int(chunk.index), "--upload-only"
                                ),
                                log_path=args.log,
                                dry_run=args.dry_run,
                                control=args.control,
                                temp_dir=args.temp_dir,
                                record_type=record_type,
                                chunk_index=chunk.index,
                            )
                            if ec == EXIT_USER_STOP:
                                return EXIT_USER_STOP
                            if ec == EXIT_SKIP_CHUNK:
                                break
                            if ec != 0:
                                failed = 1
                            break

                        force_import = bool(repair_now)
                        repair_store = None
                        if not args.skip_import and args.repair != "off":
                            from pipeline_repair import diagnose_and_repair
                            from publish_70mai import chunk_uploaded as _chunk_uploaded

                            type_store_chk = StateStore(
                                source,
                                args.temp_dir,
                                record_type,
                                state_on_sd=state_on_sd,
                            )
                            already_up = _chunk_uploaded(
                                type_store_chk.load(resume=True, quiet=True),
                                record_type,
                                chunk.index,
                                chunk=chunk,
                            )
                            if state_on_sd and not args.dry_run:
                                from import_state import ImportStateStore

                                repair_store = ImportStateStore(
                                    source,
                                    record_type,
                                    state_on_sd=True,
                                    local_dir=args.temp_dir,
                                    chunk_minutes=IMPORT_CHUNK_MINUTES,
                                    gap_seconds=args.session_gap,
                                )
                            ok_publish, _issues, actions = diagnose_and_repair(
                                source,
                                args.video_dir,
                                chunk,
                                temp_dir=args.temp_dir,
                                import_store=repair_store,
                                uploaded=already_up,
                                mode=args.repair,
                            )
                            if not ok_publish and args.repair == "auto":
                                force_import = True
                                if actions:
                                    log(
                                        f"  [repair] {len(actions)} action(s) — "
                                        "forcing import rebuild"
                                    )
                            elif not ok_publish and args.repair == "diagnose":
                                log(
                                    "  [repair] diagnose-only: blockers found — "
                                    "import will still run if merges not ready"
                                )

                        # Disk reserve: JSON/web win unless CLI locked --min-free-gb.
                        if "--min-free-gb" not in sys.argv:
                            live_free = autopilot_settings(force=True).get(
                                "min_free_gb"
                            )
                            if live_free is not None:
                                args.min_free_gb = float(live_free)

                        if not args.skip_import:
                            merges_ok = (
                                not force_import
                                and chunk_merges_ready(args.video_dir, chunk)
                            )
                            if merges_ok:
                                log(
                                    "  SSD merges already cover this window — "
                                    "skip import (reuse, no SD copy)"
                                )
                            else:
                                ec = run_import_with_retries(
                                    chunk,
                                    python=python,
                                    source=source,
                                    record_type=record_type,
                                    video_dir=args.video_dir,
                                    session_gap=args.session_gap,
                                    state_on_sd=state_on_sd,
                                    temp_dir=args.temp_dir,
                                    log_path=args.log,
                                    dry_run=args.dry_run,
                                    repair=args.repair,
                                    force_import=force_import,
                                    repair_store=repair_store,
                                    control=args.control,
                                    min_free_gb=args.min_free_gb,
                                )
                                if ec in (EXIT_USER_STOP, EXIT_SKIP_CHUNK):
                                    if ec == EXIT_USER_STOP:
                                        return EXIT_USER_STOP
                                    break
                                if ec == EXIT_REPAIR_RETRY:
                                    repair_now = True
                                    continue
                                if ec == EXIT_MERGE_NEEDS_USER:
                                    return ec
                                if ec != 0:
                                    log(
                                        f"Import failed for chunk {chunk.index} "
                                        f"(exit {ec}) — see {args.log}"
                                    )
                                    return ec

                        if "--profile" not in sys.argv:
                            live_profile = autopilot_settings(force=True).get("profile")
                            if live_profile:
                                args.profile = str(live_profile)
                        if "--privacy" not in sys.argv:
                            live_privacy = autopilot_settings(force=True).get("privacy")
                            if live_privacy:
                                args.privacy = str(live_privacy)
                        if "--min-free-gb" not in sys.argv:
                            live_free = autopilot_settings(force=True).get("min_free_gb")
                            if live_free is not None:
                                args.min_free_gb = float(live_free)

                        # Import/copy may run while upload queue is full; only compose
                        # waits so we don't create another part_NN beyond the cap.
                        if use_upload_queue:
                            if "--max-pending-parts" not in sys.argv:
                                live_pending = autopilot_settings(force=True).get(
                                    "max_pending_parts"
                                )
                                if live_pending is not None:
                                    args.max_pending_parts = max(
                                        1, int(live_pending)
                                    )
                            wp = wait_while_upload_queue_full(
                                temp_dir=args.temp_dir,
                                types=list(args.types),
                                chunks_by_type=chunks_by_type,
                                state_loaders=state_loaders,
                                check_disk=Path("."),
                                min_free_gb=args.min_free_gb,
                                max_pending_parts=args.max_pending_parts,
                            )
                            if wp:
                                return wp

                        # 1) Compose (+ prune merges); upload queue runs in parallel.
                        ec = run_step(
                            _build_publish_cmd(
                                record_type, int(chunk.index), "--compose-only"
                            ),
                            log_path=args.log,
                            dry_run=args.dry_run,
                            control=args.control,
                            temp_dir=args.temp_dir,
                            record_type=record_type,
                            chunk_index=chunk.index,
                        )
                        if ec == EXIT_USER_STOP:
                            return EXIT_USER_STOP
                        if ec == EXIT_SKIP_CHUNK:
                            break
                        if ec == EXIT_REPAIR_RETRY:
                            repair_now = True
                            continue
                        if ec != 0:
                            failed = 1
                            log(
                                f"Compose [{record_type}] chunk {chunk.index} "
                                f"finished with errors (exit {ec}) — see {args.log}"
                            )
                            # Interrupted compose (e.g. hot-reload SIGTERM) — retry
                            # same chunk instead of skipping to the next ролик.
                            if ec < 0:
                                continue
                            break

                        # 2) Prefetch next window's copy/merge (∥ upload queue).
                        if (
                            not disk_slice_mode
                            and not args.no_prefetch_import
                            and not args.skip_import
                            and not args.dry_run
                        ):
                            type_state = type_store.load(resume=True, quiet=True)
                            nxt = next_pending_chunk(
                                type_chunks,
                                after_index=int(chunk.index),
                                state=type_state,
                                temp_dir=args.temp_dir,
                                record_type=record_type,
                            )
                            if (
                                nxt is not None
                                and not chunk_merges_ready(args.video_dir, nxt)
                                and (prefetch is None or not prefetch.alive)
                            ):
                                nxt_chunk = nxt
                                nxt_rt = record_type

                                def _prefetch_runner(
                                    c=nxt_chunk, rt=nxt_rt
                                ) -> int:
                                    return run_import_with_retries(
                                        c,
                                        python=python,
                                        source=source,
                                        record_type=rt,
                                        video_dir=args.video_dir,
                                        session_gap=args.session_gap,
                                        state_on_sd=state_on_sd,
                                        temp_dir=args.temp_dir,
                                        log_path=args.log,
                                        dry_run=False,
                                        repair=args.repair,
                                        force_import=False,
                                        repair_store=None,
                                        control=args.control,
                                        min_free_gb=args.min_free_gb,
                                    )

                                prefetch = PrefetchImportHandle(
                                    chunk=nxt_chunk,
                                    record_type=nxt_rt,
                                    during_chunk=int(chunk.index),
                                )
                                prefetch.start(_prefetch_runner)
                            elif nxt is not None and chunk_merges_ready(
                                args.video_dir, nxt
                            ):
                                log(
                                    f"  Prefetch skip chunk {nxt.index}: "
                                    "SSD merges already ready"
                                )

                        if use_upload_queue:
                            part_path = compose_part_path(
                                args.temp_dir, record_type, int(chunk.index)
                            )
                            if _part_ready_for_upload(part_path):
                                log(
                                    f"  Compose done — {part_path.name} "
                                    "queued for background YouTube upload"
                                )
                            break

                        # 3) Legacy: upload inline after compose.
                        ec = run_step(
                            _build_publish_cmd(
                                record_type, int(chunk.index), "--upload-only"
                            ),
                            log_path=args.log,
                            dry_run=args.dry_run,
                            control=args.control,
                            temp_dir=args.temp_dir,
                            record_type=record_type,
                            chunk_index=chunk.index,
                        )
                        if ec == EXIT_USER_STOP:
                            return EXIT_USER_STOP
                        if ec == EXIT_SKIP_CHUNK:
                            break
                        if ec == EXIT_REPAIR_RETRY:
                            repair_now = True
                            continue
                        if ec != 0:
                            failed = 1
                            log(
                                f"Upload [{record_type}] chunk {chunk.index} "
                                f"finished with errors (exit {ec}) — see {args.log}"
                            )
                        type_state = type_store.load(resume=True, quiet=True)
                        if not chunk_is_done(type_state, chunk):
                            failed = 1
                            log(
                                f"  Retry upload chunk {chunk.index} "
                                "(composed file still pending YouTube)"
                            )
                            continue
                        break

                if prefetch is not None and prefetch.record_type == record_type:
                    log(
                        f"  Joining leftover prefetch import chunk "
                        f"{prefetch.chunk.index}…"
                    )
                    pec = prefetch.join()
                    prefetch = None
                    if pec == EXIT_USER_STOP:
                        return EXIT_USER_STOP

            if prefetch is not None:
                log(
                    f"  Joining leftover prefetch import chunk "
                    f"{prefetch.chunk.index}…"
                )
                prefetch.join()
                prefetch = None

            if upload_worker is not None:
                log("Waiting for upload queue to drain…")
                uec = upload_worker.join()
                if uec in (EXIT_USER_STOP, EXIT_SKIP_CHUNK):
                    return uec
                if uec != 0:
                    failed = max(failed, uec)

            log("")
            from publish_70mai import cleanup_after_successful_uploads, free_disk_gb

            if failed == 0 and not args.dry_run and args.prune_merged != "off":
                cleanup_after_successful_uploads(
                    video_dir=args.video_dir,
                    temp_dir=args.temp_dir,
                    state=load_merged_publish_state(
                        source,
                        args.types,
                        args.temp_dir,
                        state_on_sd=state_on_sd,
                        quiet=True,
                    ),
                    chunks=chunks,
                    types=args.types,
                    prune_merged=True,
                )

            usage = autopilot_disk_usage(
                args.video_dir, args.temp_dir, types=args.types
            )
            log(
                f"Autopilot done. Log: {args.log} | "
                f"disk free {free_disk_gb(Path('.')):.1f} GB | "
                f"video left {format_gb(usage['total'])} "
                f"(merged {format_gb(usage['merged'])}, "
                f"compose tmp {format_gb(usage['composed'])})"
            )
            for record_type in args.types:
                type_store = StateStore(
                    source, args.temp_dir, record_type, state_on_sd=state_on_sd
                )
                type_path = type_store.primary_path
                if type_path.is_file():
                    uploaded = sum(
                        1
                        for p in json.loads(type_path.read_text()).get(
                            "trip_parts", []
                        )
                        if p.get("uploaded")
                    )
                    log(
                        f"State [{record_type}]: {uploaded} trip(s) uploaded "
                        f"in {type_path.name}"
                    )
            return failed
        finally:
            dashboard.stop()

    acquire_lock(force=args.force_restart)
    setup_log_tee(args.log)
    try:
        if args.loop:
            while True:
                ec = run_once()
                if ec not in (0, 1):
                    return ec
                log(f"Loop: sleeping {SD_POLL_SEC}s before next SD check...")
                time.sleep(SD_POLL_SEC)
        return run_once()
    finally:
        close_log_tee()
        release_lock()


if __name__ == "__main__":
    raise SystemExit(main())
