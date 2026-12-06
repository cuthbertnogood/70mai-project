#!/usr/bin/env python3
"""Autopilot one-shot orchestrator with localhost web Dashboard."""

from __future__ import annotations

import argparse
import os
import signal
import re
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from autopilot_control import (
    EXIT_USER_STOP,
    clear_control,
    clear_deferred_for_run,
    consume_control,
    peek_control,
    write_command,
    write_run_state,
)
from autopilot_web import DEFAULT_HOST, DEFAULT_PORT, AutopilotWebServer

DEFAULT_TEMP_DIR = Path("video/Output/.publish_tmp")
DEFAULT_VIDEO_DIR = Path("video/Output")
DEFAULT_TYPES = ["Normal", "Event", "Parking"]
RESTART_SEC = 60
HOT_RELOAD_RESUME_FILENAME = "autopilot_hot_reload_resume"
_AUTOPILOT_CMD_RE = re.compile(r"(^|/)autopilot\.py(\s|$)")
_PUBLISH_ALL_CMD_RE = re.compile(r"(^|/)publish_all_70mai\.py(\s|$)")

# Outer supervisor respawns --worker when these change. Dashboard-only modules
# (web/sd_table/file_map/…) stay on in-process hot-reload to avoid killing
# a running import just to tweak the UI.
_WORKER_RESTART_MODULES: tuple[str, ...] = (
    "autopilot.py",
    # publish_all_70mai.py: manual restart only — auto-reload mid-upload
    # kills resumable YouTube PUT (exit -15) and skips to the next chunk.
    "publish_70mai.py",
    "import_70mai.py",
    "compose_2cam_70mai.py",
    "compose_70mai.py",
    "youtube_upload.py",
    "youtube_metadata.py",
    "youtube_upload_diagnostics.py",
    "plan_estimate.py",
    "clip_timeline.py",
    "pipeline_repair.py",
    "publish_state.py",
    "publish_paths.py",
    "probe_cache.py",
    "cleanup_uploaded_70mai.py",
    "card_storage_stats.py",
    "card_identity.py",
    "runtime_config.py",
    "import_state.py",
    "gps_70mai.py",
    "project_env.py",
    "host_perf.py",
    "autopilot_diagnostics.py",
)


def _root() -> Path:
    return Path(__file__).resolve().parent.parent


def _open_browser(url: str) -> None:
    try:
        webbrowser.open(url, new=1, autoraise=True)
    except OSError:
        pass


def hot_reload_resume_path(temp_dir: Path) -> Path:
    return temp_dir / HOT_RELOAD_RESUME_FILENAME


def mark_hot_reload_resume(temp_dir: Path) -> bool:
    """If pipeline was running, ask the next worker to continue Import."""
    from autopilot_control import read_run_state

    phase = str(read_run_state(temp_dir).get("phase") or "")
    if phase not in ("running", "restarting"):
        return False
    path = hot_reload_resume_path(temp_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("1\n", encoding="utf-8")
        return True
    except OSError as exc:
        print(f"WARN: hot-reload resume marker: {exc}", flush=True)
        return False


def consume_hot_reload_resume(temp_dir: Path) -> bool:
    path = hot_reload_resume_path(temp_dir)
    try:
        if not path.is_file():
            return False
        path.unlink()
        return True
    except OSError:
        return False


def _file_fingerprint(path: Path) -> tuple[int, int, int]:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size), int(getattr(st, "st_ino", 0)))
    except OSError:
        return (-1, -1, -1)


def _worker_restart_watch_paths() -> list[Path]:
    lib = Path(__file__).resolve().parent
    return [lib / name for name in _WORKER_RESTART_MODULES]


def _pids_matching(pattern: re.Pattern[str]) -> list[int]:
    """Live python pids whose command matches (never this process or its parent).

    Excluding PPID keeps a ``--worker`` from killing the outer hot-reload
    supervisor that spawned it.
    """
    from publish_all_70mai import _ps_ax_lines

    me = os.getpid()
    parent = os.getppid()
    pids: list[int] = []
    for line in _ps_ax_lines():
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        pid_s, cmd = parts
        if "python" not in cmd.lower() or not pattern.search(cmd):
            continue
        try:
            pid = int(pid_s)
        except ValueError:
            continue
        if pid != me and pid != parent:
            pids.append(pid)
    return pids


def takeover_previous_run() -> None:
    """Kill leftovers of an earlier run so a new launch always wins the lock.

    A supervisor killed from the console leaves an orphan conveyor holding
    ``autopilot.lock``; without takeover the new supervisor then loops on
    ``exit 1`` forever. Order matters: supervisors first (they respawn the
    conveyor), then the conveyor, then its workers.
    """
    from publish_all_70mai import (
        _clear_lock_path,
        _kill_pids,
        force_takeover_pipeline,
        log,
    )

    supervisors = _pids_matching(_AUTOPILOT_CMD_RE)
    if supervisors:
        log(f"Takeover: останавливаю прежний autopilot {supervisors}")
        _kill_pids(supervisors, label="autopilot.py")
    conveyors = _pids_matching(_PUBLISH_ALL_CMD_RE)
    if conveyors:
        log(f"Takeover: останавливаю прежний конвейер {conveyors}")
        _kill_pids(conveyors, label="publish_all_70mai.py")
    force_takeover_pipeline()
    _clear_lock_path()


def _terminate_pipeline(*, child_pid: int | None = None) -> None:
    from publish_all_70mai import force_takeover_pipeline

    if child_pid is None:
        try:
            from publish_all_70mai import _read_lock_pid

            lock_pid = _read_lock_pid()
            if lock_pid and lock_pid > 0:
                child_pid = lock_pid
        except Exception:
            pass

    force_takeover_pipeline(lock_pid=child_pid)
    if child_pid and child_pid > 0:
        try:
            os.kill(child_pid, signal.SIGTERM)
        except OSError:
            pass
        time.sleep(1)
        try:
            os.kill(child_pid, signal.SIGKILL)
        except OSError:
            pass


class AutopilotSupervisor:
    def __init__(
        self,
        *,
        temp_dir: Path,
        video_dir: Path,
        types: list[str],
        host: str,
        port: int,
        min_free_gb: float,
        open_browser: bool,
        publish_args: list[str],
        dashboard_only: bool = False,
    ) -> None:
        self.temp_dir = temp_dir
        self.video_dir = video_dir
        self.types = types
        self.host = host
        self.port = port
        self.min_free_gb = min_free_gb
        self.open_browser = open_browser
        self.publish_args = publish_args
        self.dashboard_only = dashboard_only
        self.quit_event = threading.Event()
        self.stop_requested = False
        self.start_requested = False
        self.restart_requested = False
        self.child: subprocess.Popen[str] | None = None
        self.diagnostic_child: subprocess.Popen[str] | None = None
        self._source: Path | None = None
        self._problem_watcher: threading.Thread | None = None
        self._web_server: AutopilotWebServer | None = None
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        if not dashboard_only:
            clear_control(self.temp_dir)
            clear_deferred_for_run(self.temp_dir)

    def _live_min_free_gb(self) -> float:
        try:
            from runtime_config import autopilot_settings

            value = autopilot_settings(force=True).get("min_free_gb")
            if value is not None:
                return float(value)
        except Exception:
            pass
        return float(self.min_free_gb)

    def _start_problem_log_watcher(self) -> None:
        """Background scan of work logs → problems.jsonl (independent of UI polls)."""
        if self._problem_watcher is not None and self._problem_watcher.is_alive():
            return
        try:
            from problem_log import start_problem_log_watcher

            self._problem_watcher = start_problem_log_watcher(
                self.temp_dir,
                self.quit_event,
                source_fn=lambda: self._source,
            )
        except Exception as exc:
            print(f"WARN: problem-log watcher not started: {exc}", flush=True)

    def handle_control(self, action: str, data: dict) -> str:
        action = (action or "").strip().lower()
        if action == "profile":
            from autopilot_control import read_run_state

            phase = str(read_run_state(self.temp_dir).get("phase") or "")
            if phase in ("running", "restarting", "quitting"):
                return "Профилирование доступно после завершения текущего прогона"
            if self.diagnostic_child and self.diagnostic_child.poll() is None:
                return "Профилирование уже выполняется"
            self._spawn_diagnostics()
            return "Профилирование запущено; результат появится в Dashboard"
        if action == "start":
            from autopilot_control import read_run_state
            from publish_all_70mai import find_sd_card

            phase = str(read_run_state(self.temp_dir).get("phase") or "")
            if phase in ("running", "restarting", "quitting"):
                return "Импорт уже выполняется — используйте «Перезапуск»"
            if self.dashboard_only:
                return "В режиме dashboard-only запуск недоступен"
            sd = find_sd_card()
            if sd is None:
                return "Нет SD-карты 70mai — вставьте флешку"
            self._source = sd
            self.stop_requested = False
            self.restart_requested = False
            self.start_requested = True
            write_run_state(
                self.temp_dir,
                phase="restarting",
                message="запуск импорта по кнопке",
                stop_requested=False,
                sd_path=str(sd),
            )
            return "Запуск импорта…"
        if action == "restart":
            from publish_all_70mai import find_sd_card

            if self.dashboard_only:
                return "В режиме dashboard-only перезапуск недоступен"
            if self.quit_event.is_set():
                return "Autopilot завершается"
            sd = find_sd_card()
            if sd:
                self._source = sd
            # Kill + wipe only — import starts solely via «Импорт».
            self.stop_requested = False
            self.start_requested = False
            self.restart_requested = True
            clear_control(self.temp_dir)
            _terminate_pipeline(child_pid=self.child.pid if self.child else None)
            freed = self._wipe_downloaded_for_restart(source=sd)
            write_run_state(
                self.temp_dir,
                phase="stopped",
                message=(
                    "перезапуск: файлы и статус сброшены"
                    + (f" ({freed})" if freed else "")
                    + " — нажмите «Импорт»"
                ),
                stop_requested=False,
                child_pid=None,
                sd_path=str(sd) if sd else None,
            )
            return (
                "Перезапуск: скачанные файлы удалены, «Вся карта» сброшена. "
                "Нажмите «Импорт» для старта."
            )
        if action == "quit":
            phase = ""
            try:
                from autopilot_control import read_run_state

                phase = str(read_run_state(self.temp_dir).get("phase") or "")
            except Exception:
                pass
            if (
                not self.dashboard_only
                and phase in ("running", "restarting")
            ):
                return "Quit доступен после завершения или Stop"
            self.quit_event.set()
            write_run_state(self.temp_dir, phase="quitting", message="выход")
            return "Выход…"
        if action == "stop":
            self.stop_requested = True
            self.start_requested = False
            self.restart_requested = False
            write_command(self.temp_dir, "stop")
            _terminate_pipeline(child_pid=self.child.pid if self.child else None)
            write_run_state(
                self.temp_dir,
                phase="stopped",
                message="остановлено оператором",
                stop_requested=True,
                child_pid=None,
            )
            return "Stop: прогон остановлен"
        if action == "skip":
            live: dict = {}
            try:
                from autopilot_dashboard import read_status

                live = read_status(self.temp_dir) or {}
            except Exception:
                pass
            rt = str(data.get("record_type") or live.get("record_type") or "")
            ci = data.get("chunk_index", live.get("chunk_index"))
            write_command(
                self.temp_dir,
                "skip",
                record_type=rt,
                chunk_index=int(ci) if ci is not None else None,
            )
            _terminate_pipeline(child_pid=self.child.pid if self.child else None)
            return "Skip: текущий chunk будет отложен"
        if action == "repair":
            write_command(self.temp_dir, "repair")
            return "Repair запрошен"
        if action in ("min_free_gb", "min-free-gb"):
            raw = data.get("min_free_gb", data.get("value"))
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return "Резерв диска: укажите число GB"
            if value < 0 or value > 500:
                return "Резерв диска: допустимо 0…500 GB"
            try:
                from runtime_config import update_autopilot_setting

                update_autopilot_setting("min_free_gb", value)
            except Exception as exc:
                return f"Не удалось сохранить резерв: {exc}"
            self.min_free_gb = value
            server = getattr(self, "_web_server", None)
            if server is not None:
                try:
                    server.set_min_free_gb(value)
                except Exception:
                    pass
            return f"Резерв диска: {value:g} GB (с следующего шага import/compose)"
        if action in ("max_pending_parts", "max-pending-parts"):
            raw = data.get("max_pending_parts", data.get("value"))
            try:
                value = int(raw)
            except (TypeError, ValueError):
                return "Очередь part: укажите целое N"
            if value < 1 or value > 20:
                return "Очередь part: допустимо 1…20"
            try:
                from runtime_config import update_autopilot_setting

                update_autopilot_setting("max_pending_parts", value)
            except Exception as exc:
                return f"Не удалось сохранить лимит part: {exc}"
            server = getattr(self, "_web_server", None)
            if server is not None:
                try:
                    server.set_max_pending_parts(value)
                except Exception:
                    pass
            return (
                f"Лимит незалитых part: {value} "
                "(import идёт сразу; compose ждёт свободный слот)"
            )
        return f"Неизвестная команда: {action}"

    def _wipe_downloaded_for_restart(self, *, source: Path | None) -> str:
        """Delete host merges/compose and reset Dashboard «Вся карта» status."""
        from import_70mai import format_file_size
        from publish_70mai import wipe_host_workdir

        freed = 0
        try:
            freed = wipe_host_workdir(
                self.video_dir, self.temp_dir, types=self.types
            )
        except Exception as exc:
            print(f"WARNING: wipe on restart failed: {exc}", file=sys.stderr)

        try:
            from publish_state import clear_host_card_cache, get_or_create_card_id

            if source is not None:
                card_id = get_or_create_card_id(source, create=False)
                clear_host_card_cache(
                    self.temp_dir, source, card_id=card_id
                )
        except Exception as exc:
            print(f"WARNING: clear host cache failed: {exc}", file=sys.stderr)

        try:
            if source is not None:
                from import_state import reset_sd_import_progress

                reset_sd_import_progress(source, types=self.types)
        except Exception as exc:
            print(
                f"WARNING: reset SD import progress failed: {exc}",
                file=sys.stderr,
            )

        try:
            from autopilot_dashboard import write_status

            write_status(
                self.temp_dir,
                record_type=self.types[0] if self.types else "Normal",
                chunk_index=0,
                trip_index=0,
                phase="import",
                detail="перезапуск — скачанные файлы удалены, «Вся карта» сброшена",
                percent=0.0,
                conveyors={
                    "copy": {"active": False},
                    "merge": {"active": False},
                },
            )
        except Exception:
            pass

        try:
            from autopilot_file_map import (
                clear_file_map_cache,
                seed_reset_file_map_cache,
            )

            clear_file_map_cache()
            seed_reset_file_map_cache(
                source,
                self.types,
                video_dir=self.video_dir,
                temp_dir=self.temp_dir,
            )
        except Exception:
            pass
        try:
            from autopilot_sd_table import clear_sd_table_cache

            clear_sd_table_cache()
        except Exception:
            pass
        try:
            import autopilot_web as aw

            aw._import_signature = None
        except Exception:
            pass

        try:
            clear_deferred_for_run(self.temp_dir)
        except Exception:
            pass

        # Rebuild filemap in background so «Вся карта» fills with oncard clips.
        if source is not None:
            def _rebuild() -> None:
                try:
                    from autopilot_file_map import build_file_map_payload

                    build_file_map_payload(
                        source,
                        self.types,
                        video_dir=self.video_dir,
                        temp_dir=self.temp_dir,
                        ttl_sec=0,
                    )
                except Exception:
                    pass

            threading.Thread(target=_rebuild, daemon=True).start()

        return format_file_size(freed) if freed else ""

    def _spawn_publish_all(self) -> subprocess.Popen[str]:
        root = _root()
        python = sys.executable
        cmd = [
            python,
            str(root / "lib" / "publish_all_70mai.py"),
            "--wait",
            "--no-dashboard",
            "--control",
            # Each (re)start owns the pipeline: take over leftovers from a
            # crashed conveyor instead of exiting 1 on a stale lock.
            "--force-restart",
            "--temp-dir",
            str(self.temp_dir),
            "--video-dir",
            str(self.video_dir),
            "--types",
            *self.types,
            *self.publish_args,
        ]
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        lib_dir = str(root / "lib")
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = lib_dir if not existing else f"{lib_dir}:{existing}"
        log_path = self.temp_dir / "publish_all.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handle = log_path.open("a", encoding="utf-8")
        proc = subprocess.Popen(
            cmd,
            stdout=handle,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=str(root),
        )
        return proc

    def _spawn_diagnostics(self) -> None:
        root = _root()
        cmd = [
            sys.executable,
            str(root / "lib" / "autopilot_diagnostics.py"),
            "--root",
            str(root),
            "--temp-dir",
            str(self.temp_dir),
            "--video-dir",
            str(self.video_dir),
        ]
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        lib_dir = str(root / "lib")
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = lib_dir if not existing else f"{lib_dir}:{existing}"
        self.diagnostic_child = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=str(root),
        )

    def _poll_child_control(self) -> None:
        ctrl = peek_control(self.temp_dir)
        if not ctrl:
            return
        cmd = str(ctrl.get("command") or "")
        if cmd == "stop":
            self.stop_requested = True
            _terminate_pipeline(child_pid=self.child.pid if self.child else None)

    def run_pipeline_loop(self) -> int:
        last_exit = 0
        while not self.quit_event.is_set() and not self.stop_requested:
            from publish_all_70mai import find_sd_card

            sd = find_sd_card()
            if sd:
                self._source = sd
            phase = "waiting_card" if sd is None else "running"
            write_run_state(
                self.temp_dir,
                phase=phase,
                message="ожидание SD" if sd is None else "пайплайн",
                sd_path=str(sd) if sd else None,
                stop_requested=self.stop_requested,
            )
            self.child = self._spawn_publish_all()
            write_run_state(
                self.temp_dir,
                phase="running" if sd else "waiting_card",
                message=f"pid {self.child.pid}",
                child_pid=self.child.pid,
                sd_path=str(sd) if sd else None,
            )
            while True:
                if self.quit_event.is_set():
                    _terminate_pipeline(child_pid=self.child.pid)
                    return last_exit
                if self.restart_requested:
                    _terminate_pipeline(child_pid=self.child.pid if self.child else None)
                    self.restart_requested = False
                    self.stop_requested = False
                    self.start_requested = False
                    self.child = None
                    consume_control(self.temp_dir)
                    clear_control(self.temp_dir)
                    write_run_state(
                        self.temp_dir,
                        phase="stopped",
                        message="перезапуск — нажмите «Импорт»",
                        stop_requested=False,
                        child_pid=None,
                    )
                    return EXIT_USER_STOP
                if self.stop_requested:
                    _terminate_pipeline(child_pid=self.child.pid)
                    return EXIT_USER_STOP
                self._poll_child_control()
                rc = self.child.poll() if self.child else 0
                if rc is not None:
                    last_exit = int(rc)
                    self.child = None
                    consume_control(self.temp_dir)
                    if self.restart_requested:
                        self.restart_requested = False
                        self.start_requested = False
                        self.stop_requested = False
                        clear_control(self.temp_dir)
                        write_run_state(
                            self.temp_dir,
                            phase="stopped",
                            message="перезапуск — нажмите «Импорт»",
                            stop_requested=False,
                            pipeline_exit=last_exit,
                        )
                        return EXIT_USER_STOP
                    if self.start_requested:
                        self.start_requested = False
                        self.stop_requested = False
                        clear_control(self.temp_dir)
                        break
                    if self.stop_requested or last_exit == EXIT_USER_STOP:
                        write_run_state(
                            self.temp_dir,
                            phase="stopped",
                            message="остановлено",
                            stop_requested=True,
                            pipeline_exit=last_exit,
                        )
                        return EXIT_USER_STOP
                    if last_exit == 0:
                        write_run_state(
                            self.temp_dir,
                            phase="done",
                            message="все ролики обработаны",
                            pipeline_exit=0,
                            sd_path=str(self._source) if self._source else None,
                        )
                        return 0
                    write_run_state(
                        self.temp_dir,
                        phase="restarting",
                        message=f"сбой exit {last_exit}, рестарт через {RESTART_SEC}s",
                        pipeline_exit=last_exit,
                    )
                    time.sleep(RESTART_SEC)
                    break
                time.sleep(0.5)
        return last_exit

    def run_dashboard_only(self) -> int:
        server = AutopilotWebServer(
            host=self.host,
            port=self.port,
            temp_dir=self.temp_dir,
            video_dir=self.video_dir,
            types=self.types,
            min_free_gb=self._live_min_free_gb(),
            on_control=self.handle_control,
            quit_event=self.quit_event,
            manage_run_state=False,
        )
        self._web_server = server
        try:
            server.start()
        except OSError as exc:
            print(f"ERROR: cannot bind {self.host}:{self.port} — {exc}", file=sys.stderr)
            return 1
        url = server.url
        print(f"Autopilot Dashboard (только UI, pipeline не управляется): {url}")
        self._start_problem_log_watcher()
        if self.open_browser:
            _open_browser(url)
        try:
            from publish_all_70mai import find_sd_card

            self._source = find_sd_card()
            server.set_source(self._source)
            while not self.quit_event.is_set():
                try:
                    sd = find_sd_card()
                    if sd:
                        self._source = sd
                        server.set_source(sd)
                except Exception:
                    pass
                time.sleep(2)
        finally:
            server.stop()
        return 0

    def _idle_until_next_run(
        self, server: AutopilotWebServer, last_exit: int | None
    ) -> bool:
        """Wait for Quit or «Импорт» — never auto-starts the pipeline.

        New/unknown card: wipe host leftovers + reset Dashboard, then wait
        for the Import button.
        """
        from card_identity import is_new_sd_card, read_card_id
        from publish_all_70mai import find_sd_card

        self.start_requested = False
        self.restart_requested = False
        self.stop_requested = False
        clear_control(self.temp_dir)
        clear_deferred_for_run(self.temp_dir)

        saw_absent = find_sd_card() is None
        wiped_card_id: str | None = None
        url = server.url

        while not self.quit_event.is_set():
            if self.start_requested:
                self.start_requested = False
                self.restart_requested = False
                self.stop_requested = False
                return True
            # Restart from idle: already wiped in handle_control; stay idle.
            if self.restart_requested:
                self.restart_requested = False

            sd = find_sd_card()
            if sd:
                self._source = sd
                server.set_source(sd)
            else:
                saw_absent = True
                wiped_card_id = None
                server.set_source(None)

            if last_exit is None:
                phase = "waiting_card"
                base = "ожидание"
            elif last_exit == EXIT_USER_STOP:
                phase = "stopped"
                base = "остановлено"
            elif last_exit == 0:
                phase = "done"
                base = "готово"
            else:
                phase = "error"
                base = f"завершено с кодом {last_exit}"

            if sd is None:
                phase = "waiting_card"
                msg = f"{base} — вставьте флешку, затем «Импорт»"
            else:
                new_card = is_new_sd_card(sd, temp_dir=self.temp_dir)
                card_id = read_card_id(sd)
                if saw_absent and new_card and card_id and card_id != wiped_card_id:
                    self._wipe_downloaded_for_restart(source=sd)
                    wiped_card_id = card_id
                    saw_absent = False
                    msg = (
                        "новая флешка — файлы на хосте очищены; "
                        "нажмите «Импорт»"
                    )
                    phase = "stopped" if last_exit is not None else "waiting_card"
                else:
                    if sd is not None:
                        saw_absent = False
                    status = "новая" if new_card else "известная"
                    msg = f"{base} — флешка {status}; нажмите «Импорт»"

            write_run_state(
                self.temp_dir,
                phase=phase,
                message=msg,
                pipeline_exit=last_exit,
                sd_path=str(sd) if sd else None,
                dashboard_url=url,
                stop_requested=False,
            )
            time.sleep(1.0)
        return False

    def run(self) -> int:
        if self.dashboard_only:
            return self.run_dashboard_only()
        server = AutopilotWebServer(
            host=self.host,
            port=self.port,
            temp_dir=self.temp_dir,
            video_dir=self.video_dir,
            types=self.types,
            min_free_gb=self._live_min_free_gb(),
            on_control=self.handle_control,
            quit_event=self.quit_event,
        )
        self._web_server = server
        try:
            server.start()
        except OSError as exc:
            print(f"ERROR: cannot bind {self.host}:{self.port} — {exc}", file=sys.stderr)
            return 1
        url = server.url
        print(f"Autopilot Dashboard: {url}")
        self._start_problem_log_watcher()
        if self.open_browser:
            _open_browser(url)
        pipeline_exit: int | None = None
        # Outer hot-reload supervisor left a marker → continue Import.
        if consume_hot_reload_resume(self.temp_dir):
            from publish_all_70mai import find_sd_card

            sd = find_sd_card()
            if sd is not None:
                self._source = sd
                self.start_requested = True
                print("[autopilot] hot-reload: продолжаю импорт", flush=True)
        try:
            # Import never auto-starts — wait for «Импорт» first
            # (unless hot-reload resume set start_requested above).
            while not self.quit_event.is_set():
                if not self._idle_until_next_run(server, pipeline_exit):
                    break
                self.start_requested = False
                self.stop_requested = False
                self.restart_requested = False
                clear_control(self.temp_dir)
                clear_deferred_for_run(self.temp_dir)
                try:
                    pipeline_exit = self.run_pipeline_loop()
                finally:
                    if self.child and self.child.poll() is None:
                        _terminate_pipeline(child_pid=self.child.pid)
                if self.quit_event.is_set():
                    break
        finally:
            if self.child and self.child.poll() is None:
                _terminate_pipeline(child_pid=self.child.pid)
            if self.diagnostic_child and self.diagnostic_child.poll() is None:
                self.diagnostic_child.terminate()
            server.stop()
        return int(pipeline_exit or 0)


def _temp_dir_from_argv(argv: list[str]) -> Path:
    for i, arg in enumerate(argv):
        if arg == "--temp-dir" and i + 1 < len(argv):
            return Path(argv[i + 1])
    return DEFAULT_TEMP_DIR


def _autopilot_supervisor(argv: list[str]) -> int:
    """Long-lived parent: respawn --worker when supervisor/pipeline sources change."""
    watch = [p.resolve() for p in _worker_restart_watch_paths()]
    temp_dir = _temp_dir_from_argv(argv)
    temp_dir.mkdir(parents=True, exist_ok=True)

    # Strip flags that only the parent understands / injects.
    forwarded = [
        a
        for a in argv[1:]
        if a not in ("--worker", "--no-hot-reload")
    ]
    # Parent owns takeover once; workers must not kill this parent.
    if "--no-takeover" not in forwarded and "--dashboard-only" not in forwarded:
        takeover_previous_run()
    if "--no-takeover" not in forwarded:
        forwarded = ["--no-takeover", *forwarded]

    script = str(Path(__file__).resolve())
    child: subprocess.Popen | None = None
    respawn = 0

    def _stop_child() -> None:
        nonlocal child
        if child is None or child.poll() is not None:
            child = None
        else:
            child.send_signal(signal.SIGTERM)
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
            child = None
        # Belt-and-suspenders: orphan publish_all must not outlive the worker.
        try:
            _terminate_pipeline()
        except Exception:
            pass

    def _on_signal(signum: int, _frame: object) -> None:
        _stop_child()
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    print(
        "[autopilot] auto-reload: правки publish/import/compose/autopilot.py "
        "— воркер перезапустится сам (UI — на лету без рестарта)",
        flush=True,
    )

    while True:
        fingerprints = {str(path): _file_fingerprint(path) for path in watch}
        worker_argv = [sys.executable, script, "--worker", *forwarded]
        if respawn > 0 and "--no-browser" not in worker_argv:
            worker_argv.append("--no-browser")
        child = subprocess.Popen(  # noqa: S603 — controlled argv
            worker_argv,
            cwd=str(_root()),
        )
        reload = False
        changed_name = ""
        while child.poll() is None:
            time.sleep(0.5)
            for path in watch:
                key = str(path)
                fp = _file_fingerprint(path)
                if fp != fingerprints.get(key, (-1, -1, -1)):
                    # Debounce editor multi-write (temp → rename).
                    time.sleep(0.35)
                    fingerprints = {
                        str(p): _file_fingerprint(p) for p in watch
                    }
                    changed_name = path.name
                    reload = True
                    break
            if reload:
                resumed = mark_hot_reload_resume(temp_dir)
                print(
                    f"\n[autopilot] файл изменён ({changed_name}) — "
                    f"перезапуск воркера"
                    + (" + продолжение импорта" if resumed else "")
                    + "…",
                    flush=True,
                )
                _stop_child()
                time.sleep(0.25)
                break
        else:
            code = child.returncode if child is not None else 0
            if code == 0:
                return 0
            print(
                f"\n[autopilot] воркер упал (exit {code}) — "
                "перезапуск через 1с…",
                flush=True,
            )
            time.sleep(1.0)
            respawn += 1
            continue
        respawn += 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    # Outer parent watches pipeline/supervisor sources (unless disabled).
    # Never wrap --help: takeover inside the parent would kill a live run.
    if (
        "--worker" not in argv
        and "--no-hot-reload" not in argv
        and "-h" not in argv
        and "--help" not in argv
    ):
        return _autopilot_supervisor(argv)

    parser = argparse.ArgumentParser(
        description="Autopilot: SD → import → compose → YouTube (web Dashboard)",
    )
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--temp-dir", type=Path, default=DEFAULT_TEMP_DIR)
    parser.add_argument("--video-dir", type=Path, default=DEFAULT_VIDEO_DIR)
    parser.add_argument(
        "--types",
        nargs="+",
        default=DEFAULT_TYPES,
        choices=["Normal", "Event", "Parking"],
    )
    parser.add_argument("--min-free-gb", type=float, default=10.0)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--dashboard-only",
        action="store_true",
        help="Только веб-Dashboard (не запускать publish_all)",
    )
    parser.add_argument(
        "--no-takeover",
        action="store_true",
        help="Не убивать процессы прошлого прогона при старте (по умолчанию убиваем)",
    )
    parser.add_argument(
        "--worker",
        action="store_true",
        help=argparse.SUPPRESS,  # spawned by outer hot-reload supervisor
    )
    parser.add_argument(
        "--no-hot-reload",
        action="store_true",
        help="Без внешнего auto-reload супервизора (один процесс)",
    )
    parser.add_argument(
        "publish_args",
        nargs=argparse.REMAINDER,
        help="Extra args passed to publish_all_70mai.py (after --)",
    )
    args = parser.parse_args(argv[1:])
    publish_args = list(args.publish_args)
    if publish_args and publish_args[0] == "--":
        publish_args = publish_args[1:]

    from project_env import ensure_venv_python

    ensure_venv_python()

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("ERROR: Dashboard must bind to loopback only", file=sys.stderr)
        return 1

    if "--min-free-gb" not in argv:
        try:
            from runtime_config import autopilot_settings

            live_free = autopilot_settings(force=True).get("min_free_gb")
            if live_free is not None:
                args.min_free_gb = float(live_free)
        except Exception:
            pass

    if not args.dashboard_only and not args.no_takeover:
        takeover_previous_run()

    sup = AutopilotSupervisor(
        temp_dir=args.temp_dir,
        video_dir=args.video_dir,
        types=args.types,
        host=args.host,
        port=args.port,
        min_free_gb=args.min_free_gb,
        open_browser=not args.no_browser,
        publish_args=publish_args,
        dashboard_only=args.dashboard_only,
    )

    def _worker_signal(signum: int, _frame: object) -> None:
        print(f"[autopilot] signal {signum} — остановка воркера", flush=True)
        sup.quit_event.set()
        sup.stop_requested = True
        if sup.child is not None and sup.child.poll() is None:
            _terminate_pipeline(child_pid=sup.child.pid)
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _worker_signal)
    signal.signal(signal.SIGINT, _worker_signal)
    return sup.run()


if __name__ == "__main__":
    raise SystemExit(main())
