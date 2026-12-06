#!/usr/bin/env python3
"""Live TTY dashboard for autopilot trip progress (Status / Progress / Disk / YouTube)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from publish_paths import (
    is_legacy_compose_path,
    parse_compose_output_path,
    resolve_compose_trip_path,
)

STATUS_FILENAME = "autopilot_status.json"
REASONS_FILENAME = "autopilot_trip_reasons.json"
LIVE_STATUS_PHASES = frozenset(
    {"compose", "upload", "stall", "import", "oauth"}
)


def trip_key(record_type: str, chunk_index: int, trip_index: int) -> str:
    return f"{record_type}:{chunk_index}:{trip_index}"


def reasons_path(temp_dir: Path) -> Path:
    return temp_dir / REASONS_FILENAME


def read_trip_reasons(temp_dir: Path) -> dict[str, dict]:
    path = reasons_path(temp_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_trip_reason(
    temp_dir: Path,
    *,
    record_type: str,
    chunk_index: int,
    trip_index: int,
    reason: str,
    phase: str = "",
) -> None:
    """Persist last stop/fail reason for a trip (shown in dashboard Reason column)."""
    if not reason:
        return
    key = trip_key(record_type, chunk_index, trip_index)
    reasons = read_trip_reasons(temp_dir)
    reasons[key] = {
        "reason": reason[:120],
        "phase": phase,
        "ts": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        temp_dir.mkdir(parents=True, exist_ok=True)
        path = reasons_path(temp_dir)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(reasons, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def clear_trip_reason(
    temp_dir: Path,
    *,
    record_type: str,
    chunk_index: int,
    trip_index: int,
) -> None:
    key = trip_key(record_type, chunk_index, trip_index)
    reasons = read_trip_reasons(temp_dir)
    if key not in reasons:
        return
    del reasons[key]
    try:
        path = reasons_path(temp_dir)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(reasons, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def status_path(temp_dir: Path) -> Path:
    return temp_dir / STATUS_FILENAME


def write_status(
    temp_dir: Path,
    *,
    record_type: str,
    chunk_index: int,
    trip_index: int,
    phase: str,
    detail: str = "",
    youtube_url: str | None = None,
    percent: float | None = None,
    output_bytes: int | None = None,
    stalled: bool = False,
    reason: str = "",
    card_id: str | None = None,
    session_start: str | None = None,
    conveyors: dict | None = None,
    stage_ahead: str | None = None,
    speed: float | None = None,
    speed_unit: str | None = None,
    eta: str | None = None,
    elapsed: str | None = None,
) -> None:
    """Atomic status update for the live dashboard (safe across processes)."""
    path = status_path(temp_dir)
    data = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "record_type": record_type,
        "chunk_index": chunk_index,
        "trip_index": trip_index,
        "phase": phase,
        "detail": detail,
        "youtube_url": youtube_url,
        "percent": percent,
        "output_bytes": output_bytes,
        "stalled": stalled,
        "reason": reason[:120] if reason else "",
    }
    if speed is not None:
        data["speed"] = speed
    if speed_unit:
        data["speed_unit"] = speed_unit
    if eta:
        data["eta"] = eta
    if elapsed:
        data["elapsed"] = elapsed
    if card_id:
        data["card_id"] = card_id
    if session_start:
        data["session_start"] = session_start
    if conveyors:
        data["conveyors"] = conveyors
    if stage_ahead:
        data["stage_ahead"] = stage_ahead
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        if reason:
            write_trip_reason(
                temp_dir,
                record_type=record_type,
                chunk_index=chunk_index,
                trip_index=trip_index,
                reason=reason,
                phase=phase,
            )
    except OSError:
        pass


def write_import_status(
    temp_dir: Path,
    *,
    record_type: str,
    percent: float | None = None,
    detail: str = "",
    session_start: datetime | None = None,
    conveyors: dict | None = None,
    stage_ahead: str | None = None,
) -> None:
    """Dashboard progress while import_70mai merge is running (no trip indices yet)."""
    write_status(
        temp_dir,
        record_type=record_type,
        chunk_index=0,
        trip_index=0,
        phase="import",
        detail=detail,
        percent=percent,
        session_start=(
            session_start.isoformat(timespec="seconds") if session_start else None
        ),
        conveyors=conveyors,
        stage_ahead=stage_ahead,
    )


_MERGED_TS_RE = re.compile(
    r"(?:NO|EV|PA)_(\d{8})-(\d{6})_",
    re.IGNORECASE,
)


def _parse_import_session_start(st: dict) -> datetime | None:
    raw = st.get("session_start")
    if isinstance(raw, str) and raw.strip():
        try:
            return datetime.fromisoformat(raw.strip())
        except ValueError:
            pass
    detail = str(st.get("detail") or "")
    match = _MERGED_TS_RE.search(detail)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return None


def _find_import_row(rows: list[TripRow], st: dict) -> TripRow | None:
    """Map import merge status onto a plan trip (by type + clip timestamp)."""
    record_type = str(st.get("record_type") or "")
    candidates = [r for r in rows if r.record_type == record_type and r.status != "done"]
    if not candidates:
        candidates = [r for r in rows if r.record_type == record_type]
    if not candidates:
        return None
    if record_type in ("Event", "Parking"):
        return candidates[0]
    ts = _parse_import_session_start(st)
    if ts is None:
        return candidates[0]
    for row in candidates:
        if row.trip_start is None or row.trip_end is None:
            continue
        if row.trip_start <= ts <= row.trip_end:
            return row
    return candidates[0]


def _status_active_key(rows: list[TripRow], st: dict | None) -> str | None:
    if not st:
        return None
    phase = str(st.get("phase") or "")
    if phase == "import":
        matched = _find_import_row(rows, st)
        return matched.key if matched else None
    return trip_key(
        st.get("record_type", ""),
        int(st.get("chunk_index") or 0),
        int(st.get("trip_index") or 0),
    )


def _row_is_live_overlay(
    row: TripRow,
    st: dict | None,
    active_key: str | None,
) -> bool:
    """True when this row is the single live compose/upload/import trip."""
    if not st or not active_key:
        return False
    phase = str(st.get("phase") or "")
    if phase not in LIVE_STATUS_PHASES:
        return False
    return row.key == active_key


def read_status(temp_dir: Path) -> dict | None:
    path = status_path(temp_dir)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


_LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
_MERGE_HB_RE = re.compile(
    r"… merging ((?:NO|EV|PA)_\S+\.mp4)"
    r"(?: batch (\d+)/(\d+))? \(([^)]+)\)",
)
_MERGE_BAR_RE = re.compile(
    r"Merge \[.*?\] (\d+)/(\d+) \(([\d.]+)%\)"
)
_MERGE_ARROW_RE = re.compile(r"→ ((?:NO|EV|PA)_\S+\.mp4)")
_PREFIX_TO_TYPE = {"NO": "Normal", "EV": "Event", "PA": "Parking"}


def _tail_text(path: Path, max_bytes: int = 96_000) -> str:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def read_import_progress_from_log(
    temp_dir: Path, *, max_age_sec: float = 120.0
) -> dict | None:
    """Infer live import merge progress from publish_all.log heartbeats."""
    text = _tail_text(temp_dir / "publish_all.log")
    if not text:
        return None
    last_hb: tuple[datetime, str, str, int | None, int | None] | None = None
    last_bar: tuple[datetime, int, int, float] | None = None
    last_arrow: tuple[datetime, str] | None = None
    for line in text.splitlines():
        match_ts = _LOG_TS_RE.match(line)
        if not match_ts:
            continue
        try:
            ts = datetime.strptime(match_ts.group(1), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        match = _MERGE_HB_RE.search(line)
        if match:
            last_hb = (
                ts,
                match.group(1),
                match.group(4),
                int(match.group(2)) if match.group(2) else None,
                int(match.group(3)) if match.group(3) else None,
            )
        match = _MERGE_BAR_RE.search(line)
        if match:
            last_bar = (
                ts,
                int(match.group(1)),
                int(match.group(2)),
                float(match.group(3)),
            )
        match = _MERGE_ARROW_RE.search(line)
        if match:
            last_arrow = (ts, match.group(1))

    filename = ""
    elapsed_note = ""
    latest_ts: datetime | None = None
    if last_hb:
        latest_ts, filename, elapsed_note = last_hb[0], last_hb[1], last_hb[2]
    elif last_arrow:
        latest_ts, filename = last_arrow
    elif last_bar:
        latest_ts = last_bar[0]
    else:
        return None
    if (datetime.now() - latest_ts).total_seconds() > max_age_sec:
        return None

    detail_parts: list[str] = []
    percent: float | None = None
    if last_bar:
        percent = last_bar[3]
        detail_parts.append(f"{last_bar[1]}/{last_bar[2]}")
    if filename:
        detail_parts.append(filename)
    if elapsed_note:
        detail_parts.append(elapsed_note)

    prefix = filename[:2].upper() if filename else "NO"
    record_type = _PREFIX_TO_TYPE.get(prefix, "Normal")
    session_start = None
    match = _MERGED_TS_RE.search(filename) if filename else None
    if match:
        try:
            session_start = datetime.strptime(
                match.group(1) + match.group(2), "%Y%m%d%H%M%S"
            ).isoformat(timespec="seconds")
        except ValueError:
            session_start = None

    return {
        "ts": latest_ts.isoformat(timespec="seconds"),
        "record_type": record_type,
        "chunk_index": 0,
        "trip_index": 0,
        "phase": "import",
        "detail": " · ".join(detail_parts),
        "youtube_url": None,
        "percent": percent,
        "output_bytes": None,
        "stalled": False,
        "reason": "",
        "session_start": session_start,
    }


def resolve_live_status(
    temp_dir: Path,
    *,
    rows: list | None = None,
    auto_fix: bool = True,
) -> dict | None:
    """Prefer compose/upload status; reconcile with live OS processes when wrong."""
    st = read_status(temp_dir)
    phase = str((st or {}).get("phase") or "")
    if phase in ("upload", "oauth") and auto_fix:
        st = clear_stale_upload_status(temp_dir, st)
        phase = str((st or {}).get("phase") or "")
    if phase in ("compose", "upload", "stall", "oauth") and auto_fix:
        st = reconcile_status_with_processes(temp_dir, st, rows=rows)
        phase = str((st or {}).get("phase") or "")
    if phase in ("compose", "stall") and auto_fix:
        st = refresh_stale_compose_status(temp_dir, st)
        phase = str((st or {}).get("phase") or "")
    if auto_fix:
        st = apply_live_upload_from_log(temp_dir, st)
        phase = str((st or {}).get("phase") or "")
    if auto_fix:
        st = apply_idle_done_status(temp_dir, st, rows=rows)
        phase = str((st or {}).get("phase") or "")
    # Finished/ghost status must not block live import progress on the dashboard.
    if auto_fix and phase in ("done", "fail", ""):
        try:
            if _backfill_status_from_import_log(temp_dir):
                st = read_status(temp_dir) or st
                phase = str((st or {}).get("phase") or "")
        except Exception:
            pass
    if phase in ("compose", "upload", "stall", "oauth"):
        return st
    if phase == "done":
        return st
    log_st = read_import_progress_from_log(temp_dir)
    if not log_st:
        return st
    if not st or phase != "import":
        return log_st
    try:
        st_ts = datetime.fromisoformat(str(st.get("ts") or ""))
        log_ts = datetime.fromisoformat(str(log_st.get("ts") or ""))
    except ValueError:
        return log_st
    return log_st if log_ts >= st_ts else st


_FINISHED_LOG_RE = re.compile(
    r"(All trips/events already uploaded — nothing to do\.|Autopilot done\.)"
)


def parse_autopilot_finished(temp_dir: Path) -> dict | None:
    """Last 'nothing to do' / 'Autopilot done' line from publish_all.log."""
    text = _tail_text(temp_dir / "publish_all.log", max_bytes=128_000)
    if not text:
        return None
    last: dict | None = None
    for line in text.splitlines():
        if not _FINISHED_LOG_RE.search(line):
            continue
        m = _LOG_TS_RE.match(line)
        ts: datetime | None = None
        if m:
            try:
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                ts = None
        detail = "nothing to do" if "nothing to do" in line else "Autopilot done"
        last = {"log_ts": ts, "detail": detail, "line": line.strip()}
    return last


def _pipeline_busy(procs: list) -> bool:
    return any(
        p.role in ("import", "publish", "prefetch")
        or (p.role == "ffmpeg" and "encode" in (p.tip or ""))
        for p in procs
    )


def upload_put_still_active(
    temp_dir: Path | None,
    st: dict | None,
    *,
    processes: list | None = None,
    log_fresh_sec: float = 180.0,
) -> bool:
    """True when YouTube PUT or post-PUT verify is actually running.

    Ghost ``phase=upload@100%`` left in status.json after a finished part must
    not keep the Upload panel active while import/compose of the next ролик runs.
    """
    if not st:
        return False
    phase = str(st.get("phase") or "")
    if phase not in ("upload", "oauth"):
        return False

    procs = processes
    if procs is None and temp_dir is not None:
        procs = list_pipeline_processes(temp_dir=temp_dir)
    procs = procs or []

    if temp_dir is not None:
        try:
            from publish_all_70mai import read_upload_queue_snapshot

            snap = read_upload_queue_snapshot(temp_dir)
            if isinstance(snap, dict) and snap.get("uploading"):
                return True
        except Exception:
            pass

    upload_only = False
    publish_alive = False
    for proc in procs:
        role = (
            str(getattr(proc, "role", None) or "")
            if not isinstance(proc, dict)
            else str(proc.get("role") or "")
        )
        cmd = (
            str(getattr(proc, "command", None) or "")
            if not isinstance(proc, dict)
            else str(proc.get("command") or "")
        )
        if role != "publish":
            continue
        publish_alive = True
        if "--upload-only" in cmd:
            upload_only = True
    if upload_only or phase == "oauth":
        return True

    log_detail = parse_upload_log_detail(temp_dir) if temp_dir is not None else None
    if log_detail and isinstance(log_detail.get("log_ts"), datetime):
        age = (datetime.now() - log_detail["log_ts"]).total_seconds()
        if 0 <= age <= log_fresh_sec:
            pct = log_detail.get("percent")
            if isinstance(pct, (int, float)) and float(pct) < 99.5:
                return True
            if publish_alive:
                return True

    if _status_is_stale(st):
        return False

    reason = str(st.get("reason") or st.get("detail") or "").lower()
    if st.get("youtube_url") and (
        "processing" in reason or "ждём" in reason or "youtube" in reason
    ):
        return True

    pct = st.get("percent")
    age = _status_age_seconds(st)
    if isinstance(pct, (int, float)) and float(pct) < 99.5:
        if publish_alive:
            return True
        if age is not None and age < 60:
            return True
    # Fresh 100% with publish still alive → post-PUT verify / playlist wait.
    if (
        publish_alive
        and isinstance(pct, (int, float))
        and float(pct) >= 99.5
        and age is not None
        and age < 120
    ):
        return True
    return False


def clear_stale_upload_status(
    temp_dir: Path,
    st: dict | None,
) -> dict | None:
    """Overwrite ghost upload status after PUT finished; prefer live import.

    Persists the correction to autopilot_status.json so the next poll / panel
    does not keep showing the previous ролик at 100%.
    """
    if not st:
        return st
    phase = str(st.get("phase") or "")
    if phase not in ("upload", "oauth"):
        return st
    if upload_put_still_active(temp_dir, st):
        return st

    # Prefer live import progress (next chunk) over a finished upload bar.
    try:
        if _backfill_status_from_import_log(temp_dir):
            return read_status(temp_dir) or st
    except Exception:
        pass

    inferred = infer_live_job_from_processes()
    if inferred and str(inferred.get("phase") or "") in ("compose", "stall"):
        out = dict(st)
        out.update(inferred)
        out["ts"] = datetime.now().isoformat(timespec="seconds")
        out["reason"] = ""
        _maybe_write_reconciled_status(temp_dir, out)
        return read_status(temp_dir) or out

    # Mark this part done so Upload panel goes idle until the next PUT.
    record_type = str(st.get("record_type") or "Normal")
    chunk_index = int(st.get("chunk_index") or 0) or 1
    trip_index = int(st.get("trip_index") or 0) or 1
    yt = st.get("youtube_url")
    detail = str(st.get("detail") or "").strip()
    if yt and "youtu" not in detail.lower():
        detail = str(yt)
    elif not detail or "MB/" in detail or "GB/" in detail:
        detail = "upload завершён"
    try:
        write_status(
            temp_dir,
            record_type=record_type,
            chunk_index=chunk_index,
            trip_index=trip_index,
            phase="done",
            detail=detail[:120],
            youtube_url=yt if isinstance(yt, str) else None,
            percent=100.0,
        )
    except (OSError, TypeError, ValueError):
        out = dict(st)
        out.update(
            {
                "phase": "done",
                "detail": detail[:120],
                "percent": 100.0,
                "ts": datetime.now().isoformat(timespec="seconds"),
            }
        )
        return out
    return read_status(temp_dir) or st


def apply_idle_done_status(
    temp_dir: Path,
    st: dict | None,
    *,
    rows: list | None = None,
) -> dict | None:
    """When work is finished, stop showing a ghost upload/compose from status.json.

    After Parking upload the file often stays at phase=upload@100% for hours.
    Stale handling then blanked the phase and the UI showed «ждёт» + compose-wait.
    """
    procs = list_pipeline_processes(temp_dir=temp_dir)
    if _pipeline_busy(procs):
        return st
    phase = str((st or {}).get("phase") or "")
    if phase == "done" and not _status_is_stale(st):
        return st

    finished = parse_autopilot_finished(temp_dir)
    rows_done = False
    if rows:
        chunks_done, chunk_total, _ = chunk_summary_counts(rows)
        rows_done = chunk_total > 0 and chunks_done >= chunk_total

    if not (finished or rows_done):
        return st

    detail = "все ролики залиты"
    if finished and finished.get("detail"):
        raw = str(finished["detail"])
        if "nothing to do" in raw:
            detail = "все ролики залиты — нечего загружать"
        elif "Autopilot done" in raw:
            detail = "автопилот завершил работу"
        else:
            detail = raw
    record_type = str((st or {}).get("record_type") or "")
    chunk_index = int((st or {}).get("chunk_index") or 0)
    trip_index = int((st or {}).get("trip_index") or 1)
    if rows_done and rows:
        for row in reversed(rows):
            if getattr(row, "status", "") == "done":
                record_type = row.record_type
                chunk_index = int(row.chunk_index or 1)
                trip_index = int(row.trip_index or 1)
                break
    if not record_type:
        record_type = "Normal"
    if chunk_index <= 0:
        chunk_index = 1
    try:
        write_status(
            temp_dir,
            record_type=record_type,
            chunk_index=chunk_index,
            trip_index=trip_index,
            phase="done",
            detail=detail,
            percent=100.0,
        )
    except (OSError, TypeError, ValueError):
        out = dict(st or {})
        out.update(
            {
                "phase": "done",
                "detail": detail,
                "percent": 100.0,
                "ts": datetime.now().isoformat(timespec="seconds"),
            }
        )
        return out
    return read_status(temp_dir) or st


def is_idle_complete(
    *,
    temp_dir: Path | None = None,
    rows: list | None = None,
    st: dict | None = None,
    procs: list | None = None,
) -> bool:
    """True when all uploads are done and import/compose/upload are not running."""
    if procs and _pipeline_busy(procs):
        return False
    if rows:
        chunks_done, chunk_total, _ = chunk_summary_counts(rows)
        if chunk_total > 0 and chunks_done >= chunk_total:
            return True
    if temp_dir is not None and parse_autopilot_finished(temp_dir):
        return True
    return str((st or {}).get("phase") or "") == "done"


def idle_complete_message(
    *,
    temp_dir: Path | None = None,
    rows: list | None = None,
    st: dict | None = None,
) -> str:
    """Short Russian banner when autopilot has nothing left to do."""
    detail = str((st or {}).get("detail") or "").strip()
    if detail in ("все ролики залиты — нечего загружать", "nothing to do"):
        return "✓ Всё завершено — все ролики залиты, активных этапов нет"
    if detail in ("автопилот завершил работу", "Autopilot done"):
        return "✓ Автопилот завершил работу — больше ничего не ожидаем"
    if rows:
        chunks_done, chunk_total, _ = chunk_summary_counts(rows)
        if chunk_total > 0 and chunks_done >= chunk_total:
            return (
                f"✓ Всё завершено — {chunks_done}/{chunk_total} роликов на YouTube, "
                "ожидание не требуется"
            )
    if temp_dir is not None and parse_autopilot_finished(temp_dir):
        return "✓ Всё завершено — все ролики залиты, активных этапов нет"
    return "✓ Всё завершено — ожидание не требуется"


_FFMPEG_RECORD_RE = re.compile(
    r"video/Output/(Normal|Event|Parking)/(?:Front|Back)/"
)


def _parse_publish_cli(cmd: str) -> tuple[str, int] | None:
    if "publish_70mai.py" not in cmd:
        return None
    m_type = re.search(r"--types?\s+(\S+)", cmd)
    if not m_type:
        return None
    record_type = m_type.group(1).split(",")[0]
    m_chunk = re.search(r"--chunk\s+(\d+)", cmd)
    chunk_index = int(m_chunk.group(1)) if m_chunk else 1
    return record_type, chunk_index


def _is_ffmpeg_concat_demuxer(cmd: str) -> bool:
    """True for import-style file concat, not 2-cam ``filter_complex`` concat=.

    Aligned compose builds Front/Back lanes with ``concat=n=…`` inside
    ``-filter_complex``. That must still count as encode, otherwise the
    dashboard treats live compose as merge-concat / upload and blanks the row.
    """
    lower = cmd.lower()
    if re.search(r"-f\s+concat\b", lower):
        return True
    if "concat:" in lower:  # concat protocol
        return True
    if "filter_complex" in lower and "concat=" in lower:
        return False
    if "vstack" in lower or "hstack" in lower:
        return False
    # Bare "concat" outside filter_complex (legacy merge scripts).
    return "concat" in lower


def _parse_ffmpeg_compose(cmd: str) -> dict | None:
    if "ffmpeg" not in cmd.lower():
        return None
    if _is_ffmpeg_concat_demuxer(cmd):
        return None
    m_rec = _FFMPEG_RECORD_RE.search(cmd)
    if not m_rec:
        return None
    record_type = m_rec.group(1)
    chunk_index = 1
    trip_index = 1
    m_out = re.search(r"(\S+\.publish_tmp/\S+\.mp4)\s*$", cmd)
    if m_out:
        parsed = parse_compose_output_path(Path(m_out.group(1)))
        if parsed:
            rt, ci, ti = parsed
            if rt:
                record_type = rt
            chunk_index = ci
            trip_index = ti
    return {
        "record_type": record_type,
        "chunk_index": chunk_index,
        "trip_index": trip_index,
        "phase": "compose",
    }


def infer_live_job_from_processes() -> dict | None:
    """Best-effort active compose/upload job from ps (fixes stale status.json)."""
    procs = list_pipeline_processes()
    encoding = False
    for proc in procs:
        if proc.role == "ffmpeg" and "encode" in proc.tip:
            inferred = _parse_ffmpeg_compose(proc.command)
            if inferred:
                return inferred
            encoding = True
    for proc in procs:
        if proc.role == "publish":
            parsed = _parse_publish_cli(proc.command)
            if parsed:
                record_type, chunk_index = parsed
                # publish alive without ffmpeg encode → upload (chunk path
                # often leaves status.json stuck on compose).
                return {
                    "record_type": record_type,
                    "chunk_index": chunk_index,
                    "trip_index": 1,
                    "phase": "compose" if encoding else "upload",
                }
    return None


def reconcile_status_with_processes(
    temp_dir: Path,
    st: dict | None,
    *,
    rows: list | None = None,
) -> dict | None:
    """Auto-correct status.json when it points at the wrong trip/type."""
    inferred = infer_live_job_from_processes()
    if not inferred:
        return refresh_stale_compose_status(temp_dir, st)
    st = dict(st or {})
    phase = str(st.get("phase") or "")
    if phase not in ("compose", "upload", "stall"):
        st.update(inferred)
        st["ts"] = datetime.now().isoformat(timespec="seconds")
        _maybe_write_reconciled_status(temp_dir, st)
        return st
    mismatch = (
        st.get("record_type") != inferred.get("record_type")
        or int(st.get("chunk_index") or 0) != int(inferred.get("chunk_index") or 0)
        or int(st.get("trip_index") or 0) != int(inferred.get("trip_index") or 0)
    )
    phase_mismatch = (
        phase in ("compose", "upload", "stall")
        and str(inferred.get("phase") or "") in ("compose", "upload")
        and phase != str(inferred.get("phase"))
    )
    if not mismatch and not phase_mismatch:
        return refresh_stale_compose_status(temp_dir, st)
    # Trip/type mismatch: keep progress fields. Phase-only compose→upload: drop
    # encode telemetry so log overlay can fill upload %.
    keep_progress = not phase_mismatch or str(inferred.get("phase")) == phase
    kept = {}
    if keep_progress:
        kept = {
            k: st[k]
            for k in (
                "percent",
                "output_bytes",
                "speed",
                "speed_unit",
                "eta",
                "elapsed",
                "detail",
                "stalled",
            )
            if k in st
        }
    st.update(inferred)
    st.update({k: v for k, v in kept.items() if v not in (None, "")})
    st["ts"] = datetime.now().isoformat(timespec="seconds")
    st["reason"] = ""
    _maybe_write_reconciled_status(temp_dir, st)
    return st


def apply_live_upload_from_log(
    temp_dir: Path,
    st: dict | None,
    *,
    max_age_sec: float = 180.0,
) -> dict | None:
    """If publish_all.log shows a fresh Upload line, force phase=upload for the UI.

    Parking/Event chunk upload historically omitted status_hook, so status.json
    stayed on compose@99% while the log advanced. Dashboard must follow the log.
    """
    detail = parse_upload_log_detail(temp_dir)
    if not detail:
        return st
    log_ts = detail.get("log_ts")
    if not isinstance(log_ts, datetime):
        return st
    age = (datetime.now() - log_ts).total_seconds()
    if age < 0 or age > max_age_sec:
        return st
    procs = list_pipeline_processes(temp_dir=temp_dir)
    if any(p.role == "ffmpeg" and "encode" in p.tip for p in procs):
        return st
    publish_alive = any(p.role == "publish" for p in procs)
    phase = str((st or {}).get("phase") or "")
    if phase not in ("compose", "stall", "upload", ""):
        return st
    if not publish_alive and phase == "upload" and age <= max_age_sec:
        # Keep showing last upload line briefly after publish exits.
        pass
    elif not publish_alive and phase in ("compose", "stall", ""):
        return st

    record_type = str((st or {}).get("record_type") or "")
    chunk_index = int((st or {}).get("chunk_index") or 0)
    trip_index = int((st or {}).get("trip_index") or 1)
    if not record_type or chunk_index <= 0:
        inferred = infer_live_job_from_processes()
        if inferred:
            record_type = str(inferred.get("record_type") or record_type)
            chunk_index = int(inferred.get("chunk_index") or chunk_index or 1)
            trip_index = int(inferred.get("trip_index") or trip_index or 1)
    if not record_type or chunk_index <= 0:
        return st

    pct = detail.get("percent")
    speed = detail.get("speed")
    detail_txt = " · ".join(
        x
        for x in (
            detail.get("bytes_txt") or detail.get("file") or "",
            f"{float(speed):.1f} MB/s" if isinstance(speed, (int, float)) else "",
        )
        if x
    )
    try:
        write_status(
            temp_dir,
            record_type=record_type,
            chunk_index=chunk_index,
            trip_index=trip_index,
            phase="upload",
            detail=detail_txt,
            percent=float(pct) if isinstance(pct, (int, float)) else None,
            speed=float(speed) if isinstance(speed, (int, float)) else None,
            speed_unit="MB/s" if isinstance(speed, (int, float)) else None,
            eta=str(detail.get("eta") or "") or None,
            elapsed=str(detail.get("elapsed") or "") or None,
        )
    except (OSError, TypeError, ValueError):
        st = dict(st or {})
        st.update(
            {
                "phase": "upload",
                "percent": float(pct) if isinstance(pct, (int, float)) else None,
                "detail": detail_txt,
                "speed": float(speed) if isinstance(speed, (int, float)) else None,
                "speed_unit": "MB/s",
                "eta": detail.get("eta"),
                "elapsed": detail.get("elapsed"),
                "ts": datetime.now().isoformat(timespec="seconds"),
            }
        )
        return st
    return read_status(temp_dir) or st


def _maybe_write_reconciled_status(temp_dir: Path, st: dict) -> None:
    try:
        write_status(
            temp_dir,
            record_type=str(st.get("record_type") or ""),
            chunk_index=int(st.get("chunk_index") or 0),
            trip_index=int(st.get("trip_index") or 0),
            phase=str(st.get("phase") or "compose"),
            detail=str(st.get("detail") or ""),
            youtube_url=st.get("youtube_url"),
            percent=st.get("percent"),
            output_bytes=st.get("output_bytes"),
            stalled=bool(st.get("stalled")),
            reason=str(st.get("reason") or ""),
            speed=st.get("speed"),
            speed_unit=st.get("speed_unit"),
            eta=st.get("eta"),
            elapsed=st.get("elapsed"),
        )
    except (OSError, TypeError, ValueError):
        pass


def refresh_stale_compose_status(
    temp_dir: Path,
    st: dict | None,
) -> dict | None:
    """Backfill autopilot_status.json when ffmpeg runs but encode stopped writing it."""
    if not _status_is_stale(st):
        return st
    inferred = infer_live_job_from_processes()
    if not inferred or str(inferred.get("phase") or "") not in ("compose", "stall"):
        return st
    record_type = str(inferred.get("record_type") or "Normal")
    chunk_index = int(inferred.get("chunk_index") or 0)
    trip_index = int(inferred.get("trip_index") or 0)
    if chunk_index <= 0 or trip_index <= 0:
        return st

    log_detail = parse_compose_log_detail(temp_dir, since=None)
    log_fresh = False
    if isinstance(log_detail, dict):
        log_ts = log_detail.get("log_ts")
        if isinstance(log_ts, datetime):
            log_fresh = (datetime.now() - log_ts).total_seconds() <= 120.0

    out_path = resolve_compose_trip_path(
        temp_dir, record_type, chunk_index, trip_index
    )
    out_bytes = 0
    if out_path.is_file():
        try:
            out_bytes = out_path.stat().st_size
        except OSError:
            pass

    prior = dict(st or {})
    pct = prior.get("percent")
    speed = prior.get("speed")
    speed_unit = prior.get("speed_unit")
    eta = prior.get("eta")
    elapsed = prior.get("elapsed")
    stalled = bool(prior.get("stalled"))
    reason = str(prior.get("reason") or "")

    if log_fresh and isinstance(log_detail, dict):
        if isinstance(log_detail.get("percent"), (int, float)):
            pct = float(log_detail["percent"])
        if isinstance(log_detail.get("speed"), (int, float)):
            speed = float(log_detail["speed"])
            speed_unit = str(log_detail.get("speed_unit") or "x")
        if log_detail.get("eta"):
            eta = str(log_detail["eta"])
        if log_detail.get("elapsed"):
            elapsed = str(log_detail["elapsed"])
        stalled = False
        reason = ""

    out_mb = out_bytes // (1024 * 1024)
    if isinstance(pct, (int, float)):
        detail = f"{float(pct):.0f}% ({out_mb}M"
    else:
        detail = f"encode ({out_mb}M"
    if isinstance(speed, (int, float)) and float(speed) > 0:
        detail += f" {float(speed):.2f}x"
    detail += ")"

    write_status(
        temp_dir,
        record_type=record_type,
        chunk_index=chunk_index,
        trip_index=trip_index,
        phase="stall" if stalled else "compose",
        detail=detail,
        percent=pct if isinstance(pct, (int, float)) else None,
        output_bytes=out_bytes if out_bytes > 0 else None,
        stalled=stalled,
        reason=reason,
        speed=speed if isinstance(speed, (int, float)) else None,
        speed_unit=str(speed_unit) if speed_unit else None,
        eta=str(eta) if eta else None,
        elapsed=str(elapsed) if elapsed else None,
    )
    return read_status(temp_dir)


def free_disk_gb(path: Path) -> float:
    try:
        return shutil.disk_usage(path).free / (1024**3)
    except OSError:
        return 0.0


def _merged_bytes_for_trip(video_dir: Path, record_type: str, start, end) -> int:
    from compose_70mai import scan_merged_clips
    from publish_70mai import MERGED_PRUNE_MARGIN

    lo = start - MERGED_PRUNE_MARGIN
    hi = end + MERGED_PRUNE_MARGIN
    total = 0
    for camera in ("Front", "Back"):
        try:
            clips = scan_merged_clips(
                video_dir, camera, record_type=record_type, probe=False
            )
        except OSError:
            continue
        for clip in clips:
            if clip.start >= lo and clip.end <= hi:
                try:
                    total += clip.path.stat().st_size
                except OSError:
                    pass
    return total


def _compose_trip_path(
    temp_dir: Path,
    record_type: str,
    chunk_index: int,
    trip_index: int,
) -> Path:
    return resolve_compose_trip_path(temp_dir, record_type, chunk_index, trip_index)


def _rel_path(path: Path, base: Path | None = None) -> str:
    base = (base or Path.cwd()).resolve()
    try:
        return str(path.resolve().relative_to(base))
    except ValueError:
        return str(path)


def _resolve_local_path(
    *,
    temp_dir: Path,
    video_dir: Path,
    record_type: str,
    chunk_index: int,
    trip_index: int,
    status: str,
    composed_bytes: int,
    merged_bytes: int,
    base: Path | None = None,
) -> str:
    """Best local path for this trip row (composed MP4 or merged source dirs)."""
    out = _compose_trip_path(temp_dir, record_type, chunk_index, trip_index)
    if out.is_file():
        return _rel_path(out, base)
    if status in ("compose", "upload", "stall") or composed_bytes > 0:
        return _rel_path(out, base)
    if merged_bytes > 0:
        root = _rel_path(video_dir / record_type, base)
        return f"{root}/Front+Back"
    if status == "done" and not out.is_file():
        return "—"
    return _rel_path(out, base)


def _compose_bytes(
    temp_dir: Path,
    record_type: str,
    chunk_index: int,
    trip_index: int,
) -> int:
    path = _compose_trip_path(temp_dir, record_type, chunk_index, trip_index)
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def _trip_compose_fraction(
    temp_dir: Path,
    row: TripRow,
    *,
    video_dir: Path | None,
    active_trip_index: int,
    active_trip_pct: float | None,
) -> float:
    """0..1 progress for one trip within a chunk compose."""
    if row.trip_index < active_trip_index:
        path = _compose_trip_path(
            temp_dir, row.record_type, row.chunk_index, row.trip_index
        )
        if not path.is_file():
            return 0.0
        try:
            from publish_70mai import trip_part_complete

            if trip_part_complete(
                path,
                row.duration_sec,
                video_dir=video_dir,
                record_type=row.record_type,
                trip_start=row.trip_start,
            ):
                return 1.0
        except (ImportError, OSError, ValueError, subprocess.SubprocessError):
            pass
        try:
            from compose_70mai import probe_duration

            actual = probe_duration(path)
            if row.duration_sec > 0:
                return min(1.0, actual / row.duration_sec)
        except (ImportError, OSError, ValueError, subprocess.SubprocessError):
            pass
        return 0.0
    if row.trip_index > active_trip_index:
        return 0.0
    if active_trip_pct is None:
        return 0.0
    return max(0.0, min(1.0, float(active_trip_pct) / 100.0))


def chunk_compose_percent(
    rows: list[TripRow],
    temp_dir: Path,
    st: dict,
    *,
    video_dir: Path | None = None,
) -> float | None:
    """Weighted chunk % — monotonic across per-trip ffmpeg runs (no reset to 0)."""
    if not rows or not isinstance(st, dict):
        return None
    record_type = str(st.get("record_type") or "")
    chunk_index = int(st.get("chunk_index") or 0)
    active_trip = int(st.get("trip_index") or 0)
    if not record_type or chunk_index <= 0 or active_trip <= 0:
        return None
    chunk_rows = [
        r
        for r in rows
        if r.record_type == record_type and r.chunk_index == chunk_index
    ]
    if len(chunk_rows) <= 1:
        pct = st.get("percent")
        return float(pct) if isinstance(pct, (int, float)) else None
    total = sum(max(0.0, r.duration_sec) for r in chunk_rows)
    if total <= 0:
        pct = st.get("percent")
        return float(pct) if isinstance(pct, (int, float)) else None
    trip_pct = st.get("percent")
    active_trip_pct = float(trip_pct) if isinstance(trip_pct, (int, float)) else None
    weighted = 0.0
    for row in chunk_rows:
        share = max(0.0, row.duration_sec) / total
        frac = _trip_compose_fraction(
            temp_dir,
            row,
            video_dir=video_dir,
            active_trip_index=active_trip,
            active_trip_pct=active_trip_pct,
        )
        weighted += share * frac
    return weighted * 100.0


def _row_compose_bytes(
    temp_dir: Path,
    row: TripRow,
    *,
    active_key: str | None = None,
) -> int:
    """Composed MP4 size for this dashboard row (not a reused temp path)."""
    if row.status == "done":
        return 0
    path = _compose_trip_path(
        temp_dir, row.record_type, row.chunk_index, row.trip_index
    )
    if not path.is_file():
        return 0
    # Legacy flat chunk_NN/ path — attribute to the one active row only.
    if is_legacy_compose_path(temp_dir, path) and active_key and row.key != active_key:
        return 0
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _fmt_gb(n: int) -> str:
    if n <= 0:
        return "—"
    gb = n / (1024**3)
    if gb >= 1:
        return f"{gb:.1f}G"
    return f"{n / (1024**2):.0f}M"


# Six columns — compact defaults (do not inflate trip column to fill the terminal).
_COL_HEADERS = ("№", "Поездка", "Длит", "Этап", "Размер", "YouTube")

_STATUS_LEGEND = (
    "► активно  ·  ✓ готово  ·  · ждёт",
)


def format_pipeline_legend(*, term_cols: int, compact: bool = False) -> list[str]:
    """What prefetch / copy / merge / compose / upload mean in the этапы block."""
    if compact:
        return []
    lines = [
        "── конвейер ──",
        "prefetch — фоновый import следующего ~2h ролика (SD→SSD) параллельно compose/upload текущего",
        "copy — копирование минутных клипов с SD на SSD; merge — склейка в ~10‑мин Front/Back MP4",
        "compose — 2‑cam trip MP4; concat — trip×N → один ролик; upload — resumable YouTube",
        "шапка YouTube M/N — ролики (~2h); (X/Y поездок) — сессии внутри; рM/N в таблице = тот же ролик M",
    ]
    out: list[str] = []
    for line in lines:
        out.extend(_wrap_line(line, term_cols))
    return out

# status.json older than this → idle (no ghost ►), even if procs still listed.
_STALE_STATUS_SEC = 300


def _dashboard_compact(term_rows: int) -> bool:
    """Tighter layout when the terminal is short (typical laptop ~40 lines)."""
    return term_rows < 46


def _table_width(widths: tuple[int, ...]) -> int:
    """Rendered row width including border chars between columns."""
    n = len(widths)
    if n == 0:
        return 0
    return 2 + (n - 1) + sum(w + 2 for w in widths)


def _column_widths(term_cols: int) -> tuple[int, ...]:
    """Fit 6-column table into terminal; prefer Этап over empty Поездка padding."""
    term_cols = max(56, term_cols)
    # №, trip, dur, stage, size, yt
    widths = [6, 14, 8, 22, 6, 12]
    floors = [5, 10, 6, 14, 4, 8]
    caps = [7, 16, 9, 40, 7, 14]

    def fits(w: list[int]) -> bool:
        return _table_width(tuple(w)) <= term_cols

    while not fits(widths):
        shrunk = False
        for idx in (1, 5, 3, 2, 4, 0):
            if fits(widths):
                break
            if widths[idx] > floors[idx]:
                widths[idx] -= 1
                shrunk = True
        if not shrunk:
            break

    # Extra space → Этап (progress), then YouTube id — never balloon trip date.
    for idx in (3, 5, 2, 4):
        while widths[idx] < caps[idx] and fits(
            [*widths[:idx], widths[idx] + 1, *widths[idx + 1 :]]
        ):
            widths[idx] += 1

    return tuple(widths)


def _use_two_col_trips(term_cols: int) -> bool:
    """Two side-by-side trip columns when the terminal is wide enough."""
    return term_cols >= 88


def _fmt_dur_short(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, _secs = divmod(rem, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m"
    return f"{_secs}s"


def _trip_list_col_width(term_cols: int) -> int:
    """Inner cell width for the framed trip list (1 or 2 columns)."""
    if _use_two_col_trips(term_cols):
        col_w = max(28, (term_cols - 7) // 2)
        while col_w > 20 and _table_width((col_w, col_w)) > term_cols:
            col_w -= 1
        return col_w
    col_w = max(40, term_cols - 4)
    while col_w > 20 and _table_width((col_w,)) > term_cols:
        col_w -= 1
    return col_w


def _trip_compact_line(
    *,
    marker: str,
    num: str,
    trip: str,
    dur: str,
    stage: str,
    size: str,
    youtube: str,
    width: int,
) -> str:
    """One dense trip line for the two-column list."""
    stage_s = stage.replace("↑ YouTube ", "↑").replace("сборка F+B ", "F+B ")
    bits = [f"{marker}{num}", trip, dur, stage_s, size]
    if youtube and youtube not in ("—", "-"):
        bits.append(youtube)
    return _fit_text(" ".join(bits), width)


def _two_column_pack(
    items: list[str],
    *,
    term_cols: int,
    gap: str = " │ ",
    framed: bool = True,
) -> list[str]:
    """Pack trip lines into a framed 1- or 2-column box (┏━┳━┓ / ┃ ┃ / ┗━┻━┛)."""
    if not items:
        return []
    col_w = _trip_list_col_width(term_cols)
    if _use_two_col_trips(term_cols):
        mid = (len(items) + 1) // 2
        left, right = items[:mid], items[mid:]
        if not framed:
            out: list[str] = []
            for i in range(mid):
                l = _fit_text(left[i], col_w) if i < len(left) else ""
                r = _fit_text(right[i], col_w) if i < len(right) else ""
                out.append(f"{l:<{col_w}}{gap}{r}")
            return out
        widths = (col_w, col_w)
        out = [_table_top(widths)]
        for i in range(mid):
            l = left[i] if i < len(left) else ""
            r = right[i] if i < len(right) else ""
            out.append(_table_row((l, r), widths))
        out.append(_table_bottom(widths))
        return out
    if not framed:
        return items
    widths = (col_w,)
    out = [_table_top(widths)]
    for item in items:
        out.append(_table_row((item,), widths))
    out.append(_table_bottom(widths))
    return out


def _wrap_line(text: str, width: int) -> list[str]:
    if width <= 0 or len(text) <= width:
        return [text]
    lines: list[str] = []
    rest = text
    while rest:
        if len(rest) <= width:
            lines.append(rest)
            break
        cut = rest.rfind(" | ", 0, width + 1)
        if cut < width // 3:
            cut = rest.rfind(" · ", 0, width + 1)
        if cut < width // 3:
            cut = width
        lines.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip(" |·")
    return lines


def _fit_text(text: str, width: int, *, tail: bool = False) -> str:
    if len(text) <= width:
        return text
    if width <= 1:
        return "…"
    if tail:
        return "…" + text[-(width - 1) :]
    return text[: max(0, width - 1)] + "…"


def _path_display(path: str) -> str:
    if path in ("—", "-", ""):
        return "—"
    if ".publish_tmp/" in path:
        return path.split(".publish_tmp/", 1)[1]
    for rec in ("Normal", "Event", "Parking"):
        needle = f"{rec}/"
        if needle in path:
            return path[path.index(needle) :]
    return path


def _path_for_column(path: str, width: int) -> str:
    if path in ("—", "-", ""):
        return "—"
    if len(path) <= width:
        return path
    compact = _path_display(path)
    if len(compact) <= width:
        return compact
    return _fit_text(compact, width, tail=True)


def _local_path_priority(row: TripRow) -> tuple[int, int]:
    phase_rank = {
        "upload": 0,
        "compose": 1,
        "stall": 2,
        "import": 3,
        "composed": 4,
        "pending": 5,
        "fail": 6,
        "oauth": 7,
    }
    return (phase_rank.get(row.status, 50), row.overall_index or 0)


def _row_show_local_path(row: TripRow) -> bool:
    path = (row.local_path or "").strip()
    if path in ("—", "-", ""):
        return False
    if row.status == "done" and row.youtube_url:
        return False
    return True


def format_local_files_block(
    rows: list[TripRow],
    *,
    term_cols: int,
    limit: int = 1,
    compact: bool = False,
) -> list[str]:
    """Single newest local path (by trip date) for trips not yet on YouTube."""
    if compact:
        return []
    del limit  # kept for callers; always one row
    candidates = [r for r in rows if _row_show_local_path(r)]
    if not candidates:
        return []

    def _trip_when(row: TripRow) -> datetime:
        if row.trip_start is not None:
            return row.trip_start
        return datetime.min

    row = max(candidates, key=lambda r: (_trip_when(r), r.overall_index or 0))
    path = (row.local_path or "").strip()
    if path in ("—", "-", ""):
        return []

    total = len(rows)
    out: list[str] = []
    out.extend(
        _wrap_line(
            "── Локальные файлы ──  open путь  (до загрузки на YouTube)",
            term_cols,
        )
    )
    num = chunk_display_num(row)
    trip = _trip_display(row)
    line = f"{num} {trip}  {path}"
    out.extend(_wrap_line(line, term_cols))
    return out


def _youtube_display(url: str | None) -> str:
    if not url:
        return "—"
    u = url.strip()
    for prefix in ("https://", "http://"):
        if u.startswith(prefix):
            u = u[len(prefix) :]
    if u.startswith("youtu.be/"):
        vid = u.split("youtu.be/", 1)[1].split("?")[0].split("&")[0]
        return f"youtu.be/{vid}"
    if "watch?v=" in u:
        vid = u.split("watch?v=", 1)[1].split("&")[0]
        return f"youtu.be/{vid}"
    return u


def _youtube_for_column(url: str | None, width: int) -> str:
    disp = _youtube_display(url)
    if width < 19 and disp.startswith("youtu.be/"):
        vid = disp.split("/", 1)[1]
        if len(vid) <= width:
            return vid
        return _fit_text(vid, width, tail=True)
    if len(disp) <= width:
        return disp
    return _fit_text(disp, width, tail=True)


def _table_top(widths: tuple[int, ...]) -> str:
    return "┏" + "┳".join("━" * (w + 2) for w in widths) + "┓"


def _table_sep(widths: tuple[int, ...]) -> str:
    return "┣" + "┳".join("━" * (w + 2) for w in widths) + "┫"


def _table_bottom(widths: tuple[int, ...]) -> str:
    return "┗" + "┻".join("━" * (w + 2) for w in widths) + "┛"


def _table_row(cells: tuple[str, ...], widths: tuple[int, ...]) -> str:
    padded = []
    for cell, w in zip(cells, widths):
        text = cell if len(cell) <= w else _fit_text(cell, w)
        padded.append(f" {text:<{w}} ")
    return "┃" + "┃".join(padded) + "┃"


def _short_reason(reason: str) -> str:
    """One-line summary for fail/stall footer (hide HTML blobs)."""
    if not reason or reason == "—":
        return "—"
    text = reason.strip()
    if text.startswith("upload:"):
        text = text[len("upload:") :].strip()
    if text.startswith("oauth:") or "invalid_grant" in text.lower():
        return "YouTube OAuth: повторный вход — см. publish_all.log"
    if "Upload chunk failed" in text:
        m = re.search(r"\((\d+)\)", text)
        code = m.group(1) if m else "?"
        return f"загрузка на YouTube: HTTP {code}"
    if text.startswith("ffmpeg"):
        return text[:80]
    return text[:80]


_FAIL_LOG_RE = re.compile(
    r"(?:ERROR:|✗ merge failed|Import failed|Import had merge failure|"
    r"\[repair\] retry|ffprobe validation:|forcing import rebuild)",
    re.I,
)


def _format_fail_ts(ts: str) -> str:
    """Normalize repair/log timestamps to `YYYY-MM-DD HH:MM:SS` (local)."""
    raw = (ts or "").strip()
    if not raw:
        return ""
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        if len(raw) >= 19 and raw[4] == "-" and raw[10] == " " and raw[13] == ":":
            return raw[:19]
        return ""


def _split_log_ts(line: str) -> tuple[str, str]:
    """Return (`YYYY-MM-DD HH:MM:SS` or '', body)."""
    if len(line) > 20 and line[4] == "-" and line[10] == " " and line[13] == ":":
        return line[:19], line[20:].lstrip()
    return "", line


def collect_failure_lines(
    temp_dir: Path, *, limit: int = 6, source: Path | None = None
) -> list[str]:
    """Recent repair + import/merge errors for the dashboard «Сбои» footer."""
    repair_ranked: list[tuple[int, str]] = []
    log_items: list[str] = []
    _code_rank = {
        "bad_clip_skip": -20,
        "merge_short": 0,
        "merge_fb_mismatch": 1,
        "merge_stale": 2,
        "compose_gap": 3,
        "compose_part_stale": 4,
        "state_drift": 5,
        "rebuild_merge": 6,
    }

    try:
        from import_70mai import bad_clips_log_path, sd_bad_clips_log_path

        bad_paths = [bad_clips_log_path(temp_dir)]
        if source is not None:
            try:
                sd_path = sd_bad_clips_log_path(source)
                if sd_path not in bad_paths:
                    bad_paths.append(sd_path)
            except OSError:
                pass
        import json

        for bad_path in bad_paths:
            if not bad_path.is_file():
                continue
            for line in bad_path.read_text(encoding="utf-8").splitlines()[-12:]:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                name = str(entry.get("name") or "")
                reason = str(entry.get("reason") or "")
                action = str(entry.get("action") or "skip")
                where = "/".join(
                    p
                    for p in (
                        str(entry.get("record_type") or ""),
                        str(entry.get("camera") or ""),
                    )
                    if p
                )
                head = f"bad_clip {action}"
                if where:
                    head += f" {where}"
                if name:
                    head += f": {name}"
                if reason:
                    head += f" ({reason})"
                ts = _format_fail_ts(str(entry.get("ts") or ""))
                text = f"{ts} {head}" if ts else head
                repair_ranked.append((-20, text[:140]))
    except Exception:
        pass

    try:
        from pipeline_repair import read_recent_repairs

        for entry in read_recent_repairs(temp_dir, limit=16):
            action = str(entry.get("action") or "")
            code = str(entry.get("code") or "")
            detail = str(entry.get("detail") or "").strip()
            rec = str(entry.get("record_type") or "")
            cam = str(entry.get("camera") or "")
            where = "/".join(p for p in (rec, cam) if p)
            label = code or action or "repair"
            head = f"repair {label}"
            if where:
                head += f" {where}"
            if detail:
                head += f": {detail}"
            ts = _format_fail_ts(str(entry.get("ts") or ""))
            text = f"{ts} {head}" if ts else head
            text = text[:140]
            rank = _code_rank.get(code, 50)
            if action == "diagnosed":
                rank -= 10
            repair_ranked.append((rank, text))
    except Exception:
        pass

    log_text = _tail_text(temp_dir / "publish_all.log", max_bytes=160_000)
    for raw in log_text.splitlines():
        if not _FAIL_LOG_RE.search(raw):
            continue
        # Skip noisy probe/progress lines that mention "fail" in ETA.
        if "Merge [" in raw and "fail " in raw and "ERROR" not in raw:
            continue
        ts, body = _split_log_ts(raw.strip())
        body = body.strip()
        if not body:
            continue
        text = f"{ts} {body}" if ts else body
        text = text[:140]
        if text in log_items:
            continue
        log_items.append(text)

    repair_ranked.sort(key=lambda x: x[0])
    repair_items: list[str] = []
    for _, text in repair_ranked:
        if text not in repair_items:
            repair_items.append(text)

    half = max(2, limit // 2)
    repairs = repair_items[:half]
    logs = log_items[-(limit - len(repairs)) :]
    out = repairs + logs
    seen: set[str] = set()
    uniq: list[str] = []
    for text in out:
        if text in seen:
            continue
        seen.add(text)
        uniq.append(text)
    return uniq[-limit:]


_LIVE_LOG_RE = re.compile(
    r"(?:\[copy\]|\[merge\]|Encode:|encoding\b|Upload\b|\[prefetch|"
    r"Merging\s+|concat batch|ok in \d+s|\d+(?:\.\d+)?\s*MB/s|"
    r"speed=\d|Autopilot |Conveyor |Importing |copy∥|merge∥|"
    r"part \d+/\d+|clip \d+/\d+)",
    re.I,
)


def collect_live_log_lines(temp_dir: Path, *, limit: int = 4) -> list[str]:
    """Recent progress lines from raw logs — proves the pipeline is not hung."""
    ranked: list[tuple[datetime, str]] = []
    seen: set[str] = set()
    for path in _compose_log_paths(temp_dir)[:8]:
        text = _tail_text(path, max_bytes=64_000)
        if not text:
            continue
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            if _FAIL_LOG_RE.search(line):
                continue
            if not _LIVE_LOG_RE.search(line):
                continue
            ts_s, body = _split_log_ts(line)
            body = body.strip()
            if not body:
                continue
            text_out = f"{ts_s} {body}" if ts_s else body
            text_out = text_out[:140]
            if text_out in seen:
                continue
            seen.add(text_out)
            try:
                dt = (
                    datetime.strptime(ts_s, "%Y-%m-%d %H:%M:%S")
                    if ts_s
                    else datetime.fromtimestamp(path.stat().st_mtime)
                )
            except (ValueError, OSError):
                dt = datetime.now()
            ranked.append((dt, text_out))
    ranked.sort(key=lambda item: item[0])
    lines = [text for _, text in ranked[-limit:]]
    if lines:
        return lines
    # Fallback: last log snippet even if it didn't match progress patterns.
    age, snip = log_last_activity(temp_dir)
    if snip:
        prefix = f"{_human_etime_seconds(age)} назад · " if age is not None else ""
        return [f"{prefix}{snip}"[:140]]
    return []


def format_live_log_block(
    temp_dir: Path,
    *,
    term_cols: int,
    limit: int = 4,
    compact: bool = False,
) -> list[str]:
    """Lines above «Сбои»: current work from raw logs."""
    if compact:
        limit = min(limit, 2)
    lines = collect_live_log_lines(temp_dir, limit=limit)
    age, _snip = log_last_activity(temp_dir)
    if compact and not lines:
        return []
    header = "── Сейчас (лог) ──"
    if age is not None:
        header += f"  {_human_etime_seconds(age)} назад"
        if age >= 300:
            header += "  (возможно зависло)"
    out: list[str] = []
    out.extend(_wrap_line(header, term_cols))
    if not lines:
        out.extend(_wrap_line("лог молчит — нет свежего прогресса", term_cols))
        return out
    for line in lines:
        out.extend(_wrap_line(f"→ {line}", term_cols))
    return out


_UPLOADED_DONE_RE = re.compile(
    r"Uploaded:\s+https?://(?:www\.)?youtu\.be/(?P<vid>[\w-]+)\s+"
    r"\((?P<size>[^,]+),\s*(?P<elapsed>[^)]+)\)"
)
_YOUTUBE_ID_RE = re.compile(r"youtu\.be/([\w-]+)")


def _parse_size_token(text: str) -> int | None:
    text = text.strip()
    m = re.match(r"([\d.]+)\s*(GB|MB|KB|B)\b", text, flags=re.I)
    if not m:
        return None
    amount = float(m.group(1))
    unit = m.group(2).upper()
    mult = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}
    return int(amount * mult.get(unit, 1))


def _youtube_id_from_url(url: str | None) -> str | None:
    if not url:
        return None
    m = _YOUTUBE_ID_RE.search(url)
    return m.group(1) if m else None


def collect_uploaded_rollups(rows: list) -> tuple[float, int, set[str]]:
    """Sum uploaded footage (sec) and unique YouTube ids from dashboard rows."""
    by_chunk: dict[tuple[str, int], list] = {}
    for row in rows:
        if getattr(row, "status", "") != "done":
            continue
        ck = (str(row.record_type), int(row.chunk_index))
        by_chunk.setdefault(ck, []).append(row)
    total_sec = 0.0
    video_ids: set[str] = set()
    for chunk_rows in by_chunk.values():
        total_sec += sum(max(0.0, float(r.duration_sec)) for r in chunk_rows)
        for row in chunk_rows:
            vid = _youtube_id_from_url(getattr(row, "youtube_url", None))
            if vid:
                video_ids.add(vid)
                break
    return total_sec, len(by_chunk), video_ids


def parse_upload_log_stats(temp_dir: Path) -> dict[str, dict[str, float | int]]:
    """Last Uploaded: line per video_id → elapsed_sec, size_bytes."""
    log_path = temp_dir / "publish_all.log"
    out: dict[str, dict[str, float | int]] = {}
    try:
        with log_path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = _UPLOADED_DONE_RE.search(line)
                if not m:
                    continue
                vid = m.group("vid")
                elapsed = _parse_duration_token(m.group("elapsed")) or 0.0
                size_b = _parse_size_token(m.group("size")) or 0
                out[vid] = {"elapsed_sec": elapsed, "size_bytes": size_b}
    except OSError:
        pass
    return out


def summarize_youtube_upload_stats(
    rows: list,
    temp_dir: Path,
) -> dict[str, float | int] | None:
    """Aggregate uploaded footage vs net YouTube upload time from publish_all.log."""
    footage_sec, n_videos, video_ids = collect_uploaded_rollups(rows)
    if n_videos <= 0:
        return None
    log_stats = parse_upload_log_stats(temp_dir)
    upload_sec = 0.0
    upload_bytes = 0
    matched = 0
    for vid in video_ids:
        entry = log_stats.get(vid)
        if not entry:
            continue
        matched += 1
        upload_sec += float(entry.get("elapsed_sec") or 0.0)
        upload_bytes += int(entry.get("size_bytes") or 0)
    return {
        "footage_sec": footage_sec,
        "n_videos": n_videos,
        "upload_sec": upload_sec,
        "upload_bytes": upload_bytes,
        "log_matched": matched,
    }


def format_upload_stats_block(
    rows: list,
    temp_dir: Path,
    *,
    term_cols: int,
    idle_complete: bool = False,
    compact: bool = False,
) -> list[str]:
    """Footer: total uploaded footage vs net YouTube upload wall time."""
    stats = summarize_youtube_upload_stats(rows, temp_dir)
    if not stats:
        return []
    from import_70mai import format_duration

    footage = format_duration(float(stats["footage_sec"]))
    n = int(stats["n_videos"])
    upload_sec = float(stats["upload_sec"])
    upload_txt = format_duration(upload_sec) if upload_sec > 0 else "—"
    size_txt = ""
    upload_bytes = int(stats["upload_bytes"])
    if upload_bytes > 0:
        from publish_all_70mai import format_gb

        size_txt = f" · {format_gb(upload_bytes)}"
    header = "── Итог YouTube ──" if idle_complete else "── YouTube ──"
    if idle_complete:
        line = (
            f"{header}  {n} рол. · {footage} видео{size_txt} · "
            f"загрузка {upload_txt}"
        )
    else:
        line = (
            f"{header}  залито {n} рол. · {footage} видео{size_txt} · "
            f"загрузка {upload_txt}"
        )
    if int(stats["log_matched"]) < n:
        line += f" (лог {stats['log_matched']}/{n})"
    if compact and len(line) > term_cols - 2:
        line = (
            f"{header}  {n}р · {footage} · up {upload_txt}"
            + (f" · {format_gb(upload_bytes)}" if upload_bytes > 0 else "")
        )
    return _wrap_line(line, term_cols)


def format_failures_block(
    temp_dir: Path,
    *,
    term_cols: int,
    limit: int = 5,
    source: Path | None = None,
    compact: bool = False,
) -> list[str]:
    """Footer lines: «Сбои» header (with bad-file counter) + recent failures."""
    if compact:
        limit = min(limit, 2)
    fails = collect_failure_lines(temp_dir, limit=limit, source=source)
    bad_n = 0
    try:
        from import_70mai import count_bad_clip_records, count_bad_files_on_sd

        on_sd = count_bad_files_on_sd(source)
        in_log = count_bad_clip_records(temp_dir)
        bad_n = max(on_sd, in_log)
    except Exception:
        bad_n = 0
    header = "── Сбои ──"
    if bad_n:
        header += f"  битых файлов: {bad_n}"
    out: list[str] = []
    if compact and not fails:
        return out
    out.extend(_wrap_line(header, term_cols))
    if not fails:
        out.extend(_wrap_line("нет свежих сбоев", term_cols))
        return out
    for line in fails:
        out.extend(_wrap_line(f"⚠ {line}", term_cols))
    return out


def format_problems_block(
    temp_dir: Path,
    *,
    term_cols: int,
    limit: int = 6,
    source: Path | None = None,
    compact: bool = False,
) -> list[str]:
    """Footer lines: «Проблемы / узкие места» from problems.jsonl."""
    if compact:
        limit = min(limit, 3)
    try:
        from problem_log import collect_problem_payload

        payload = collect_problem_payload(temp_dir, source=source, limit=limit)
    except Exception:
        return []
    lines = list(payload.get("lines") or [])
    analysis = payload.get("analysis") or {}
    if compact and not lines and not analysis.get("total"):
        return []
    header = "── Проблемы / узкие места ──"
    total = int(analysis.get("total") or 0)
    if total:
        header += f"  всего {total}"
    bottleneck = str(analysis.get("latest_bottleneck") or "").strip()
    out: list[str] = []
    out.extend(_wrap_line(header, term_cols))
    if bottleneck:
        out.extend(_wrap_line(f"→ {bottleneck}", term_cols))
    if not lines:
        out.extend(_wrap_line("нет записей в problems.jsonl", term_cols))
        return out
    for line in lines:
        out.extend(_wrap_line(f"• {line}", term_cols))
    rec = str(analysis.get("recommendation") or "").strip()
    if rec and not compact:
        out.extend(_wrap_line(f"↳ {rec}", term_cols))
    return out


_PART_DUR_CACHE: dict[str, tuple[float, float, float]] = {}  # path -> (mtime, size, dur)


def _probe_part_duration(path: Path, ffprobe: str) -> float | None:
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    cached = _PART_DUR_CACHE.get(key)
    if cached and cached[0] == st.st_mtime and cached[1] == float(st.st_size):
        return cached[2]
    try:
        from import_70mai import probe_duration_safe

        dur = probe_duration_safe(path, ffprobe)
    except Exception:
        return None
    if dur is None:
        return None
    _PART_DUR_CACHE[key] = (st.st_mtime, float(st.st_size), float(dur))
    return float(dur)


def _sum_parking_part_durations(
    video_dir: Path | None, output_name: str
) -> tuple[float | None, int]:
    """Sum ffprobe durations of `_part_*.mp4` in the merge stage dir."""
    if not video_dir or not output_name:
        return None, 0
    stem = Path(output_name).stem
    try:
        from import_70mai import find_tool

        ffprobe = find_tool("ffprobe")
    except Exception:
        ffprobe = shutil.which("ffprobe") or "ffprobe"
    total = 0.0
    n = 0
    try:
        for stage_root in video_dir.glob("*/*/.merge_stage"):
            part_dir = stage_root / stem
            if not part_dir.is_dir():
                continue
            for part in sorted(part_dir.glob("_part_*.mp4")):
                dur = _probe_part_duration(part, ffprobe)
                if dur is None:
                    continue
                total += dur
                n += 1
            if n:
                return total, n
    except OSError:
        return None, 0
    return (total, n) if n else (None, 0)


def format_parking_merge_hint(
    temp_dir: Path,
    *,
    term_cols: int,
    import_alive: bool = False,
    video_dir: Path | None = None,
    compact: bool = False,
) -> list[str]:
    """Live Parking duration: сейчас Xs / цель ~7309s (short был ~6889s)."""
    if compact and import_alive:
        return []
    detail = parse_merge_log_detail(temp_dir)
    cam = str((detail or {}).get("camera") or "")
    output = str((detail or {}).get("output") or "")
    is_parking = "Parking" in cam or output.startswith("PA_")
    if not is_parking and not import_alive:
        st = resolve_live_status(temp_dir)
        if not st or str(st.get("record_type") or "") != "Parking":
            return []
        is_parking = True
    if not is_parking:
        return []

    batch_cur = (detail or {}).get("batch_cur")
    batch_total = (detail or {}).get("batch_total")
    final_n = (detail or {}).get("final_parts")
    done_name = (detail or {}).get("last_done_name") or ""
    done_note = (detail or {}).get("last_done_note") or ""
    session_min = (detail or {}).get("session_min")
    try:
        target_sec = float(session_min) * 60.0 if session_min else 7309.0
    except (TypeError, ValueError):
        target_sec = 7309.0
    short_sec = 6889.0

    from import_70mai import MERGE_SHORT_STRIKE_LIMIT, read_merge_short_strikes

    now_sec, part_n = _sum_parking_part_durations(video_dir, output)
    strikes = 0
    if video_dir and output:
        stem = Path(output).stem
        try:
            for stage_root in video_dir.glob("*/*/.merge_stage"):
                sp = stage_root / stem
                if sp.is_dir():
                    strikes = read_merge_short_strikes(sp)
                    break
        except OSError:
            strikes = 0
    # Prefer live output file after final concat / DONE.
    if video_dir and output:
        out_path = None
        try:
            for cand in video_dir.glob(f"*/*/{output}"):
                if cand.is_file():
                    out_path = cand
                    break
        except OSError:
            out_path = None
        if out_path is not None:
            try:
                from import_70mai import find_tool, probe_duration_safe

                ffprobe = find_tool("ffprobe")
                od = probe_duration_safe(out_path, ffprobe)
            except Exception:
                od = None
            if od is not None:
                now_sec = float(od)

    def _fmt_sec(sec: float) -> str:
        from import_70mai import format_duration

        return f"{format_duration(sec)} ({sec:.0f}s)"

    now_txt = _fmt_sec(now_sec) if now_sec is not None else "…"
    target_txt = _fmt_sec(target_sec)
    pct = ""
    if now_sec is not None and target_sec > 0:
        pct = f" · {100.0 * now_sec / target_sec:.1f}%"

    strike_txt = (
        f" · short-strikes {strikes}/{MERGE_SHORT_STRIKE_LIMIT}"
        if strikes
        else ""
    )

    if batch_cur is not None and batch_total is not None and not final_n:
        tip = (
            f"Parking: part {batch_cur}/{batch_total}"
            f" ({part_n} parts on disk) · сейчас {now_txt} / цель {target_txt}"
            f"{pct}{strike_txt} · short был {_fmt_sec(short_sec)}"
        )
    elif final_n:
        tip = (
            f"Parking: final concat {final_n} parts · сейчас {now_txt} / "
            f"цель {target_txt}{pct}{strike_txt} · short был {_fmt_sec(short_sec)}"
        )
    elif done_name.startswith("PA_") and done_note:
        tip = (
            f"Parking DONE {done_name}: сейчас {now_txt} / цель {target_txt}"
            f"{pct}{strike_txt} · ({done_note})"
        )
    else:
        tip = (
            f"Parking: сейчас {now_txt} / цель {target_txt}{pct}{strike_txt} · "
            f"short был {_fmt_sec(short_sec)}"
        )
    return list(_wrap_line(tip, term_cols))


def _human_etime_seconds(sec: int) -> str:
    sec = max(0, int(sec))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes:02d}m"
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def _parse_ps_etime(etime: str) -> int:
    """Parse macOS/Linux ``ps etime`` ([[dd-]hh:]mm:ss) → seconds."""
    etime = etime.strip()
    if not etime:
        return 0
    days = 0
    rest = etime
    if "-" in etime:
        day_s, rest = etime.split("-", 1)
        try:
            days = int(day_s)
        except ValueError:
            days = 0
    parts = rest.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 3:
        h, m, s = nums
    elif len(nums) == 2:
        h, m, s = 0, nums[0], nums[1]
    elif len(nums) == 1:
        h, m, s = 0, 0, nums[0]
    else:
        return 0
    return days * 86400 + h * 3600 + m * 60 + s


_PROC_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("watchdog", re.compile(r"watch_publish_all_70mai", re.I)),
    ("autopilot", re.compile(r"publish_all_70mai\.py", re.I)),
    ("import", re.compile(r"import_70mai\.py", re.I)),
    ("compose", re.compile(r"compose_(?:70mai|2cam_70mai)\.py", re.I)),
    ("publish", re.compile(r"publish_70mai\.py", re.I)),
    ("ffmpeg", re.compile(r"(?:^|[/\s])ffmpeg(?:\s|$)", re.I)),
)


def _classify_proc(cmd: str) -> tuple[str, str] | None:
    """Return (role, short_tip) or None if not a pipeline process."""
    if "autopilot_dashboard" in cmd:
        return None
    if "Cursor Helper" in cmd or "extension-host" in cmd:
        return None
    for role, pat in _PROC_RULES:
        if not pat.search(cmd):
            continue
        m = re.search(
            r"(import_70mai\.py|publish_all_70mai\.py|publish_70mai\.py|"
            r"compose_[^\s]+\.py|watch_publish_all_70mai\.sh|ffmpeg)",
            cmd,
        )
        tip = m.group(1) if m else role
        if role == "ffmpeg":
            if _is_ffmpeg_concat_demuxer(cmd):
                tip = "ffmpeg concat"
            elif "-i" in cmd:
                tip = "ffmpeg encode"
        return role, tip
    return None


@dataclass(frozen=True)
class PipelineProc:
    pid: int
    etime_sec: int
    role: str
    tip: str
    command: str = ""


@dataclass(frozen=True)
class PrefetchImportState:
    chunk_index: int
    record_type: str
    during_chunk: int = 0
    pid: int | None = None
    active: bool = True
    skip_reason: str = ""


_PREFETCH_SUMMARY_RE = re.compile(
    r"Prefetch import chunk (\d+) ∥ compose/upload chunk (\d+)"
)
_PREFETCH_BG_RE = re.compile(
    r"\[prefetch background\] chunk (\d+) \[(Normal|Event|Parking)\]"
)
_PREFETCH_SKIP_RE = re.compile(
    r"Prefetch chunk (\d+) skipped: (.+)$"
)


def resolve_prefetch_import(
    temp_dir: Path,
    procs: list[PipelineProc],
) -> PrefetchImportState | None:
    """Background import of the next chunk while publish runs on the current one."""
    import_procs = [p for p in procs if p.role in ("import", "prefetch")]
    text = _tail_text(temp_dir / "publish_all.log", max_bytes=256_000)
    prefetch_chunk: int | None = None
    record_type = "Normal"
    during_chunk = 0
    for line in text.splitlines():
        m = _PREFETCH_SUMMARY_RE.search(line)
        if m:
            prefetch_chunk = int(m.group(1))
            during_chunk = int(m.group(2))
        m = _PREFETCH_BG_RE.search(line)
        if m:
            prefetch_chunk = int(m.group(1))
            record_type = m.group(2)

    publish_alive = any(
        p.role in ("publish", "compose", "ffmpeg") for p in procs
    )
    for proc in procs:
        if proc.role == "publish":
            parsed = _parse_publish_cli(proc.command)
            if parsed:
                record_type, during_chunk = parsed
        elif proc.role == "ffmpeg" and during_chunk <= 0:
            inferred = _parse_ffmpeg_compose(proc.command)
            if inferred:
                record_type = str(inferred.get("record_type") or record_type)
                during_chunk = int(inferred.get("chunk_index") or 0)

    if import_procs:
        last_prefetch_idx = max(
            text.rfind("[prefetch background]"),
            text.rfind("Prefetch import chunk"),
        )
        last_sync_idx = text.rfind("  Import: SD→SSD stage, then concat")
        log_prefetch = last_prefetch_idx >= 0 and last_prefetch_idx >= last_sync_idx
        if publish_alive or log_prefetch:
            return PrefetchImportState(
                chunk_index=prefetch_chunk or 0,
                record_type=record_type,
                during_chunk=during_chunk,
                pid=import_procs[0].pid,
                active=True,
            )

    if not publish_alive:
        return None

    skip_chunk: int | None = None
    skip_reason = ""
    for line in text.splitlines():
        m = _PREFETCH_SKIP_RE.search(line)
        if m:
            skip_chunk = int(m.group(1))
            skip_reason = m.group(2).strip()

    if skip_chunk and skip_reason and (during_chunk <= 0 or skip_chunk > during_chunk):
        return PrefetchImportState(
            chunk_index=skip_chunk,
            record_type=record_type,
            during_chunk=during_chunk,
            active=False,
            skip_reason=skip_reason,
        )

    last_prefetch_idx = max(
        text.rfind("[prefetch background]"),
        text.rfind("Prefetch import chunk"),
    )
    last_sync_idx = text.rfind("  Import: SD→SSD stage, then concat")
    log_prefetch = last_prefetch_idx >= 0 and last_prefetch_idx >= last_sync_idx
    if not log_prefetch:
        return None

    return PrefetchImportState(
        chunk_index=prefetch_chunk or 0,
        record_type=record_type,
        during_chunk=during_chunk,
        pid=None,
        active=False,
        skip_reason="import завершён, следующий chunk ждёт compose/upload",
    )


def format_prefetch_stage(
    prefetch: PrefetchImportState,
    log_fallback: dict[str, str] | None = None,
) -> str:
    if not prefetch.active and prefetch.skip_reason:
        bits = [f"prefetch ch.{prefetch.chunk_index} пауза"]
        if prefetch.during_chunk:
            bits.append(f"∥ publish ch.{prefetch.during_chunk}")
        bits.append(prefetch.skip_reason)
        return " · ".join(bits)
    bits: list[str] = [f"prefetch ch.{prefetch.chunk_index}"]
    if prefetch.during_chunk:
        bits.append(f"∥ publish ch.{prefetch.during_chunk}")
    if log_fallback:
        if log_fallback.get("copy"):
            bits.append(f"copy {log_fallback['copy']}")
        elif log_fallback.get("merge"):
            bits.append(f"merge {log_fallback['merge']}")
    return " · ".join(bits)


def list_pipeline_processes(*, temp_dir: Path | None = None) -> list[PipelineProc]:
    """Live OS processes related to autopilot (pid, runtime, role)."""
    try:
        out = subprocess.check_output(
            ["ps", "ax", "-o", "pid=,etime=,command="],
            text=True,
            encoding="utf-8",
            errors="replace",
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return []
    found: list[PipelineProc] = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^(\d+)\s+(\S+)\s+(.*)$", line)
        if not m:
            continue
        classified = _classify_proc(m.group(3))
        if not classified:
            continue
        role, tip = classified
        cmd = m.group(3)
        found.append(
            PipelineProc(
                pid=int(m.group(1)),
                etime_sec=_parse_ps_etime(m.group(2)),
                role=role,
                tip=tip,
                command=cmd,
            )
        )
    prefetch: PrefetchImportState | None = None
    if temp_dir is not None:
        prefetch = resolve_prefetch_import(temp_dir, found)
    elif any(p.role in ("publish", "compose") for p in found):
        if any(p.role == "import" for p in found):
            prefetch = PrefetchImportState(chunk_index=0, record_type="Normal")
    if prefetch is not None:
        relabeled: list[PipelineProc] = []
        for proc in found:
            if proc.role == "import":
                relabeled.append(
                    PipelineProc(
                        pid=proc.pid,
                        etime_sec=proc.etime_sec,
                        role="prefetch",
                        tip=f"chunk {prefetch.chunk_index}" if prefetch.chunk_index else proc.tip,
                        command=proc.command,
                    )
                )
            else:
                relabeled.append(proc)
        found = relabeled
    order = {
        "autopilot": 0,
        "import": 1,
        "prefetch": 1,
        "compose": 2,
        "publish": 3,
        "ffmpeg": 4,
        "watchdog": 5,
    }
    found.sort(key=lambda p: (order.get(p.role, 9), -p.etime_sec, p.pid))
    return found


def _format_pipeline_processes(
    procs: list[PipelineProc],
    *,
    prefetch: PrefetchImportState | None = None,
    limit: int = 6,
) -> list[str]:
    if not procs:
        return ["proc: —"]
    bits: list[str] = []
    for p in procs[:limit]:
        label = p.role
        if p.role == "prefetch" and prefetch and prefetch.chunk_index:
            label = f"prefetch ch.{prefetch.chunk_index}"
        bits.append(f"{label}:{p.pid}/{_human_etime_seconds(p.etime_sec)}")
    line = "proc: " + " · ".join(bits)
    if len(procs) > limit:
        line += f" · +{len(procs) - limit}"
    return [line]


_WATCHDOG_EVENT_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \[watchdog\] (.+)$"
)
_WATCHDOG_ATTEMPT_RE = re.compile(r"=== Attempt (\d+) ===")
_WATCHDOG_CONFIG_RE = re.compile(
    r"Watchdog started \(restart=(\d+)s, stop_on_success=(\d+)"
)


@dataclass(frozen=True)
class WatchdogSnapshot:
    alive: bool
    pid: int | None
    attempt: int | None
    restart_sec: int | None
    stop_on_success: bool | None
    awake: bool
    last_event: str
    last_event_ts: datetime | None


def _parse_import_cli(cmd: str) -> str | None:
    if "import_70mai.py" not in cmd:
        return None
    m = re.search(r"--types?\s+(\S+)", cmd)
    return m.group(1).split(",")[0] if m else None


def _parse_autopilot_flags(cmd: str) -> str:
    flags = [
        f.removeprefix("--")
        for f in ("--wait", "--skip-import", "--force-restart", "--dry-run")
        if f in cmd
    ]
    return " ".join(flags) if flags else "run"


def _proc_work_detail(
    proc: PipelineProc,
    *,
    log_fallback: dict[str, str] | None,
    prefetch: PrefetchImportState | None,
) -> str:
    cmd = proc.command or proc.tip
    if proc.role == "watchdog":
        return "supervisor"
    if proc.role == "autopilot":
        return _parse_autopilot_flags(cmd)
    if proc.role in ("import", "prefetch"):
        rt = _parse_import_cli(cmd) or (
            prefetch.record_type if prefetch else ""
        )
        bits: list[str] = []
        if rt:
            bits.append(rt)
        if prefetch and prefetch.chunk_index and proc.role == "prefetch":
            bits.append(f"ch.{prefetch.chunk_index}")
        if log_fallback:
            if log_fallback.get("copy"):
                bits.append(log_fallback["copy"][:40])
            elif log_fallback.get("merge"):
                bits.append(log_fallback["merge"][:40])
        elif not bits:
            bits.append(proc.tip)
        return " · ".join(bits)
    if proc.role == "publish":
        parsed = _parse_publish_cli(cmd)
        if parsed:
            return f"{parsed[0]} ch.{parsed[1]}"
        return proc.tip
    if proc.role == "compose":
        m = re.search(r"compose_[^\s]+\.py", cmd)
        return m.group(0) if m else proc.tip
    if proc.role == "ffmpeg":
        inferred = _parse_ffmpeg_compose(cmd)
        if inferred:
            return (
                f"{inferred['record_type']} ch.{inferred['chunk_index']} "
                f"{proc.tip}"
            )
        return proc.tip
    return proc.tip


def resolve_watchdog_snapshot(
    temp_dir: Path,
    procs: list[PipelineProc],
) -> WatchdogSnapshot:
    wd_proc = next((p for p in procs if p.role == "watchdog"), None)
    text = _tail_text(temp_dir / "publish_all_watchdog.log", max_bytes=128_000)
    attempt: int | None = None
    restart_sec: int | None = None
    stop_on_success: bool | None = None
    awake = False
    last_event = ""
    last_event_ts: datetime | None = None
    for line in text.splitlines():
        m = _WATCHDOG_EVENT_RE.match(line.strip())
        if not m:
            continue
        try:
            ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        msg = m.group(2).strip()
        last_event_ts = ts
        last_event = msg
        m_attempt = _WATCHDOG_ATTEMPT_RE.search(msg)
        if m_attempt:
            attempt = int(m_attempt.group(1))
        m_cfg = _WATCHDOG_CONFIG_RE.search(msg)
        if m_cfg:
            restart_sec = int(m_cfg.group(1))
            stop_on_success = m_cfg.group(2) == "1"
        if "Awake on" in msg or "Awake partial" in msg or "awake=1" in msg:
            awake = True
    return WatchdogSnapshot(
        alive=wd_proc is not None,
        pid=wd_proc.pid if wd_proc else None,
        attempt=attempt,
        restart_sec=restart_sec,
        stop_on_success=stop_on_success,
        awake=awake,
        last_event=last_event,
        last_event_ts=last_event_ts,
    )


def log_last_activity(temp_dir: Path) -> tuple[int | None, str]:
    """Age (sec) and short snippet of the last publish_all.log line."""
    log_path = temp_dir / "publish_all.log"
    text = _tail_text(log_path, max_bytes=8192)
    if not text:
        return None, ""
    last_ts: datetime | None = None
    last_line = ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = _LOG_TS_RE.match(line)
        if m:
            try:
                last_ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
        last_line = line
    if last_ts is None:
        try:
            age = max(
                0,
                int(time.time() - log_path.stat().st_mtime),
            )
        except OSError:
            return None, last_line[:72]
        return age, last_line[:72]
    age = max(0, int((datetime.now() - last_ts).total_seconds()))
    snippet = last_line
    if _LOG_TS_RE.match(snippet):
        snippet = snippet.split(" ", 2)[-1] if " " in snippet else snippet
    return age, snippet[:72]


def summarize_merge_stages(video_dir: Path | None) -> list[str]:
    if video_dir is None or not video_dir.is_dir():
        return []
    out: list[str] = []
    try:
        for stage_root in sorted(video_dir.glob("*/*/.merge_stage")):
            if not stage_root.is_dir():
                continue
            n_sess = sum(1 for p in stage_root.iterdir() if p.is_dir())
            total = 0
            for root, _, files in os.walk(stage_root):
                for name in files:
                    try:
                        total += (Path(root) / name).stat().st_size
                    except OSError:
                        pass
            if total <= 0:
                continue
            rel = stage_root.relative_to(video_dir)
            cam = str(rel).replace("/.merge_stage", "")
            from publish_all_70mai import format_gb

            out.append(f"{cam} stage {format_gb(total)} ({n_sess} sess)")
    except OSError:
        pass
    return out


def _format_one_process_line(
    role: str,
    *,
    alive: bool,
    pid: int | None,
    etime_sec: int | None,
    detail: str,
    extra: str = "",
) -> str:
    mark = "✓" if alive else "✗"
    pid_s = str(pid) if pid else "—"
    etime_s = _human_etime_seconds(etime_sec) if etime_sec is not None else "—"
    parts = [f"  {mark} {role:<9} {pid_s} · {etime_s}"]
    if detail:
        parts.append(detail)
    if extra:
        parts.append(extra)
    return " · ".join(parts)


def format_process_detail_block(
    *,
    temp_dir: Path,
    video_dir: Path | None,
    procs: list[PipelineProc],
    prefetch: PrefetchImportState | None = None,
    log_fallback: dict[str, str] | None = None,
    compact: bool = False,
    idle_complete: bool = False,
) -> list[str]:
    """Multi-line process supervisor block for the dashboard."""
    wd = resolve_watchdog_snapshot(temp_dir, procs)
    by_role = {p.role: p for p in procs}
    if compact:
        bits: list[str] = []
        wd_proc = by_role.get("watchdog")
        wd_mark = "wd✓" if wd.alive else "wd✗"
        wd_id = wd_proc.pid if wd_proc else (wd.pid or "—")
        bits.append(f"{wd_mark}{wd_id}")
        auto = by_role.get("autopilot")
        if auto:
            bits.append(f"auto✓{auto.pid}")
        elif not wd.alive:
            bits.append("auto✗")
        imp = by_role.get("import") or by_role.get("prefetch")
        if imp:
            detail = _proc_work_detail(
                imp, log_fallback=log_fallback, prefetch=prefetch
            )
            bits.append(f"imp✓{imp.pid} {detail[:36]}")
        for role in ("compose", "publish", "ffmpeg"):
            proc = by_role.get(role)
            if proc:
                bits.append(f"{role[:4]}✓{proc.pid}")
        log_age, log_snip = log_last_activity(temp_dir)
        if log_age is not None:
            bits.append(f"log {_human_etime_seconds(log_age)}")
        stages = summarize_merge_stages(video_dir)
        if stages:
            bits.append(stages[0][:40])
        elif log_snip and log_age is not None and log_age >= 300:
            bits.append("зависло?")
        line = "proc: " + " · ".join(bits)
        if not wd.alive and not procs:
            line += " · ⚠ ./scripts/autopilot.sh"
        elif idle_complete and not any(
            p.role in ("import", "publish", "prefetch")
            or (p.role == "ffmpeg" and "encode" in (p.tip or ""))
            for p in procs
        ):
            line += " · простаивает (всё залито)"
        return [line]

    lines = ["процессы:"]

    wd_extra_bits: list[str] = []
    if wd.attempt is not None:
        wd_extra_bits.append(f"attempt {wd.attempt}")
    if wd.restart_sec is not None:
        wd_extra_bits.append(f"restart {wd.restart_sec}s")
    if wd.stop_on_success is True:
        wd_extra_bits.append("stop_on_success")
    if wd.awake:
        wd_extra_bits.append("awake")
    wd_proc = by_role.get("watchdog")
    lines.append(
        _format_one_process_line(
            "watchdog",
            alive=wd.alive,
            pid=wd_proc.pid if wd_proc else wd.pid,
            etime_sec=wd_proc.etime_sec if wd_proc else None,
            detail="supervisor",
            extra=" · ".join(wd_extra_bits),
        )
    )
    if not wd.alive and wd.last_event:
        age = ""
        if wd.last_event_ts:
            age = f" {_human_etime_seconds(int((datetime.now() - wd.last_event_ts).total_seconds()))} назад"
        lines.append(f"         последнее{age}: {wd.last_event[:64]}")

    for role in ("autopilot", "import", "prefetch", "compose", "publish", "ffmpeg"):
        proc = by_role.get(role)
        if proc is None:
            continue
        label = role
        if role == "prefetch" and prefetch and prefetch.chunk_index:
            label = f"prefetch ch.{prefetch.chunk_index}"
        lines.append(
            _format_one_process_line(
                label,
                alive=True,
                pid=proc.pid,
                etime_sec=proc.etime_sec,
                detail=_proc_work_detail(
                    proc, log_fallback=log_fallback, prefetch=prefetch
                ),
            )
        )

    expected = ("autopilot", "watchdog")
    for role in expected:
        if role in by_role or (role == "watchdog" and wd.alive):
            continue
        if role == "watchdog":
            continue  # already handled above
        lines.append(
            _format_one_process_line(role, alive=False, pid=None, etime_sec=None, detail="нет")
        )

    log_age, log_snip = log_last_activity(temp_dir)
    log_bits: list[str] = []
    if log_age is not None:
        log_bits.append(f"log {_human_etime_seconds(log_age)} назад")
    else:
        log_bits.append("log —")
    if log_snip:
        log_bits.append(log_snip)
    if log_age is not None and log_age >= 300 and log_snip:
        log_bits.append("(возможно зависло)")
    lines.append("  " + " · ".join(log_bits))

    for stage_line in summarize_merge_stages(video_dir):
        lines.append(f"  stage: {stage_line}")

    if not procs and not wd.alive:
        lines.append("  ⚠ автопилот остановлен — ./scripts/autopilot.sh")
    elif idle_complete and not _pipeline_busy(procs):
        lines.append("  ✓ автопилот простаивает — все ролики залиты, активных этапов нет")

    return lines


def _status_age_seconds(st: dict | None) -> int | None:
    if not st:
        return None
    raw = st.get("ts")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        t0 = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return max(0, int((datetime.now() - t0).total_seconds()))


def _status_is_stale(st: dict | None) -> bool:
    age = _status_age_seconds(st)
    return bool(age is not None and age >= _STALE_STATUS_SEC)


def _status_age_line(st: dict | None) -> str | None:
    sec = _status_age_seconds(st)
    if sec is None:
        return None
    phase = str(st.get("phase") or "?") if st else "?"
    if sec >= _STALE_STATUS_SEC:
        # Plain Russian: STALE ≠ current work; file simply wasn't updated.
        return (
            f"файл статуса устарел {_human_etime_seconds(sec)} "
            f"(последняя запись: {phase}) — не текущая работа"
        )
    return f"status: {phase} {_human_etime_seconds(sec)} ago"


_COPY_OK_RE = re.compile(
    r"\[copy\]\s+(?:(Front|Back)\s+)?\d+/\d+:\s+ok in (\d+)s",
)
_COPY_SIZE_RE = re.compile(r"\((\d+)\s*MB\)")
_COPY_LOG_RE = re.compile(
    r"\[copy\]\s+(?:(Front|Back)\s+)?(\d+/\d+):\s+(\S+)(?:\s+\(([^)]+)\))?",
)
_MERGE_CAMERA_LINE_RE = re.compile(
    r"Merging\s+((?:Normal|Event|Parking)/(?:Front|Back))",
)
_MERGE_LOG_RE = re.compile(
    r"\[merge\]\s+(.+)$",
)
_MERGE_BATCH_RE = re.compile(
    r"\[merge\]\s+(?:concat batch|part) (\d+)/(\d+)"
    r"(?: \((\d+) (?:inputs|clips)\))?",
)
_MERGE_FINAL_RE = re.compile(
    r"\[merge\]\s+final concat (\d+) parts",
)
_MERGE_HB_DETAIL_RE = re.compile(
    r"… merging ((?:NO|EV|PA)_\S+\.mp4)"
    r"(?: (?:batch|part) (\d+)/(\d+))? \(([^)]+)\)",
)
_MERGE_OUTPUT_RE = re.compile(r"→ ((?:NO|EV|PA)_\S+\.mp4)")
_MERGE_CAMERA_RE = re.compile(
    r"TOTAL:.*\| merging \| ([^|]+) \|",
)
_MERGE_SESSION_RE = re.compile(
    r"\[(\d+)/(\d+)\] session \d+/\d+ \| (\d+) clips, ([\d.]+) min",
)
_MERGE_DONE_RE = re.compile(
    r"\[merge\] DONE ((?:NO|EV|PA)_\S+\.mp4): (\d+) MB in (.+)$",
)

# {partial_path: {size, t, speed_mbps}}
_MERGE_SPEED_CACHE: dict[str, dict] = {}


def _parse_duration_token(text: str) -> float | None:
    """Parse import_70mai-style duration tokens (30s, 2m 15s, 1h 2m) → seconds."""
    text = text.strip()
    if not text:
        return None
    total = 0.0
    for amount, unit in re.findall(r"(\d+)\s*([dhms])", text, flags=re.I):
        n = int(amount)
        u = unit.lower()
        if u == "d":
            total += n * 86400
        elif u == "h":
            total += n * 3600
        elif u == "m":
            total += n * 60
        else:
            total += n
    return total if total > 0 else None


def _find_merge_partial(
    video_dir: Path | None, output_name: str, batch_idx: int | None
) -> Path | None:
    if not video_dir or not output_name:
        return None
    stem = Path(output_name).stem
    try:
        for stage_root in video_dir.glob("*/*/.merge_stage"):
            partial_dir = stage_root / stem
            if not partial_dir.is_dir():
                continue
            if batch_idx is not None:
                for name in (
                    f"_part_{batch_idx}.mp4",
                    f"_partial_{batch_idx}.mp4",
                ):
                    candidate = partial_dir / name
                    if candidate.is_file():
                        return candidate
            parts = sorted(partial_dir.glob("_part_*.mp4"))
            if parts:
                return parts[-1]
            partials = sorted(partial_dir.glob("_partial_*.mp4"))
            if partials:
                return partials[-1]
    except OSError:
        return None
    return None


def _sample_merge_speed_mbps(path: Path) -> float | None:
    """Estimate concat throughput from part/partial output (decimal MB/s)."""
    key = str(path.resolve())
    try:
        size = path.stat().st_size
        now = time.monotonic()
    except OSError:
        return None
    prev = _MERGE_SPEED_CACHE.get(key)
    if not prev:
        _MERGE_SPEED_CACHE[key] = {"size": size, "t": now}
        return None
    dt = now - float(prev.get("t") or 0)
    ds = size - int(prev.get("size") or 0)
    if dt < 0.4 or ds <= 0:
        return float(prev["speed"]) if prev.get("speed") is not None else None
    speed = ds / dt / 1_000_000
    _MERGE_SPEED_CACHE[key] = {"size": size, "t": now, "speed": speed}
    return speed


def parse_merge_log_detail(temp_dir: Path | None) -> dict | None:
    """Rich merge snapshot: output file, batch, inputs, camera, speed hints."""
    if temp_dir is None:
        return None
    text = _tail_text(temp_dir / "publish_all.log")
    if not text:
        return None

    output = ""
    camera = ""
    batch_cur = batch_total = inputs = None
    elapsed = ""
    session_clips = session_min = ""
    merge_done = merge_total = None
    last_done_speed: float | None = None
    batch_started_at: datetime | None = None
    final_parts: int | None = None
    last_done_name = ""
    last_done_note = ""

    for line in text.splitlines():
        m = _LOG_TS_RE.match(line)
        ts = None
        if m:
            try:
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                ts = None
        m = _MERGE_DONE_RE.search(line)
        if m:
            done_mb = float(m.group(2))
            done_sec = _parse_duration_token(m.group(3))
            if done_sec and done_sec > 0:
                last_done_speed = done_mb / done_sec
            last_done_name = m.group(1)
            last_done_note = f"{m.group(2)} MB in {m.group(3)}"
            if not output:
                output = m.group(1)
        m = _MERGE_CAMERA_RE.search(line)
        if m:
            camera = m.group(1).strip()
        m = _MERGE_CAMERA_LINE_RE.search(line)
        if m:
            camera = m.group(1).strip()
        m = _MERGE_SESSION_RE.search(line)
        if m:
            session_clips = m.group(3)
            session_min = m.group(4)
            merge_done = int(m.group(1)) - 1
            merge_total = int(m.group(2))
        m = _MERGE_OUTPUT_RE.search(line)
        if m:
            output = m.group(1)
        m = _MERGE_FINAL_RE.search(line)
        if m:
            final_parts = int(m.group(1))
        m = _MERGE_BATCH_RE.search(line)
        if m:
            batch_cur = int(m.group(1))
            batch_total = int(m.group(2))
            if m.group(3):
                inputs = int(m.group(3))
            if ts is not None:
                batch_started_at = ts
        m = _MERGE_HB_DETAIL_RE.search(line)
        if m:
            output = m.group(1)
            if m.group(2) and m.group(3):
                batch_cur = int(m.group(2))
                batch_total = int(m.group(3))
            elapsed = m.group(4).strip()

    if not output and batch_cur is None and final_parts is None:
        return None

    return {
        "output": output,
        "camera": camera,
        "batch_cur": batch_cur,
        "batch_total": batch_total,
        "inputs": inputs,
        "elapsed": elapsed,
        "session_clips": session_clips,
        "session_min": session_min,
        "merge_done": merge_done,
        "merge_total": merge_total,
        "final_parts": final_parts,
        "last_done_name": last_done_name,
        "last_done_note": last_done_note,
        "last_done_speed_mbps": last_done_speed,
        "batch_started_at": (
            batch_started_at.isoformat(timespec="seconds")
            if batch_started_at
            else None
        ),
        "active": batch_cur is not None or bool(elapsed) or final_parts is not None,
    }


def format_merge_detail(
    detail: dict | None,
    *,
    video_dir: Path | None = None,
) -> tuple[str, str | None]:
    """Return (short lane text, optional second detail line)."""
    if not detail:
        return "", None
    output = str(detail.get("output") or "").strip()
    short = Path(output).name[:36] if output else ""
    batch_cur = detail.get("batch_cur")
    batch_total = detail.get("batch_total")
    inputs = detail.get("inputs")
    elapsed = str(detail.get("elapsed") or "").strip()
    camera = str(detail.get("camera") or "").strip()

    speed: float | None = None
    partial = _find_merge_partial(
        video_dir,
        output,
        int(batch_cur) if batch_cur is not None else None,
    )
    if partial is not None:
        speed = _sample_merge_speed_mbps(partial)
        if speed is None:
            raw_start = detail.get("batch_started_at")
            if isinstance(raw_start, str) and raw_start.strip():
                try:
                    started = datetime.fromisoformat(raw_start.strip())
                    sec = max(1.0, (datetime.now() - started).total_seconds())
                    speed = partial.stat().st_size / sec / 1_000_000
                except (OSError, ValueError):
                    speed = None
    if speed is None:
        speed = detail.get("last_done_speed_mbps")

    parts: list[str] = []
    if batch_cur is not None and batch_total is not None:
        parts.append(f"part {batch_cur}/{batch_total}")
    if inputs is not None:
        parts.append(f"{inputs} клипов")
    if camera:
        parts.append(camera)
    if isinstance(speed, (int, float)) and speed > 0:
        parts.append(f"{speed:.1f} MB/s")
    if elapsed:
        parts.append(elapsed)
    if partial is not None:
        try:
            gb = partial.stat().st_size / 1_000_000_000
            parts.append(f"partial {gb:.2f} GB")
        except OSError:
            pass
    sess_clips = detail.get("session_clips")
    sess_min = detail.get("session_min")
    if sess_clips and sess_min and not parts:
        parts.append(f"{sess_clips} clips · {sess_min} min")

    detail_line = " · ".join(parts) if parts else None
    return short, detail_line


def _copy_speed_from_log(temp_dir: Path | None) -> float | None:
    """Recent SD→SSD copy throughput (decimal MB/s) from ok-in-Ns lines."""
    detail = parse_copy_log_detail(temp_dir)
    if not detail:
        return None
    speed = detail.get("avg_mbps")
    return float(speed) if isinstance(speed, (int, float)) else None


def _parse_copy_fraction(text: str) -> tuple[int, int] | None:
    m = re.search(r"(\d+)/(\d+)", text)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _camera_from_clip_name(name: str) -> str:
    """Infer Front/Back from 70mai clip / merge names (*F.MP4, *_F.mp4)."""
    upper = name.upper()
    if upper.endswith("F.MP4") or upper.endswith("_F.MP4") or "/_F" in upper:
        return "Front"
    if upper.endswith("B.MP4") or upper.endswith("_B.MP4") or "/_B" in upper:
        return "Back"
    if upper.endswith("F") or "_F/" in upper or upper.endswith("_F"):
        return "Front"
    if upper.endswith("B") or "_B/" in upper or upper.endswith("_B"):
        return "Back"
    return ""


def parse_copy_log_detail(temp_dir: Path | None) -> dict | None:
    """Rich copy snapshot: file, N/M, size, speed, camera, ETA."""
    if temp_dir is None:
        return None
    text = _tail_text(temp_dir / "publish_all.log", max_bytes=96_000)
    if not text:
        return None

    file_name = ""
    cur = total = None
    size_mb: float | None = None
    camera = ""
    started_at: datetime | None = None
    last_ok_sec: float | None = None
    speeds: list[float] = []
    ok_secs: list[float] = []
    last_start_mb = 126.0
    in_progress = False

    for line in text.splitlines():
        m_ts = _LOG_TS_RE.match(line)
        ts = None
        if m_ts:
            try:
                ts = datetime.strptime(m_ts.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                ts = None

        m_merge_cam = _MERGE_CAMERA_LINE_RE.search(line)
        if m_merge_cam:
            camera = m_merge_cam.group(1).strip()
        m_cam = _MERGE_CAMERA_RE.search(line)
        if m_cam:
            camera = m_cam.group(1).strip()

        if "[copy]" not in line:
            continue

        m_ok = _COPY_OK_RE.search(line)
        if m_ok:
            if m_ok.group(1):
                cam_only = m_ok.group(1)
                if cam_only and "/" not in camera:
                    camera = cam_only
                elif cam_only:
                    # Keep Type/Cam if we have it; else Front/Back
                    if not camera.endswith(cam_only):
                        camera = (
                            f"{camera.rsplit('/', 1)[0]}/{cam_only}"
                            if "/" in camera
                            else cam_only
                        )
            sec = float(m_ok.group(2))
            if sec > 0:
                ok_secs.append(sec)
                speeds.append(last_start_mb / sec)
                last_ok_sec = sec
            in_progress = False
            continue

        m = _COPY_LOG_RE.search(line)
        if not m or "ok in" in line:
            continue
        cam_tok = m.group(1) or ""
        frac = m.group(2)
        file_name = m.group(3)
        size_raw = m.group(4) or ""
        if cam_tok:
            if "/" in camera and camera.rsplit("/", 1)[-1] in ("Front", "Back"):
                camera = f"{camera.rsplit('/', 1)[0]}/{cam_tok}"
            elif "/" in camera:
                camera = f"{camera}/{cam_tok}" if not camera.endswith(cam_tok) else camera
            else:
                camera = cam_tok
        else:
            inferred = _camera_from_clip_name(file_name)
            if inferred:
                if "/" in camera:
                    camera = f"{camera.rsplit('/', 1)[0]}/{inferred}"
                else:
                    camera = inferred
        try:
            cur_s, total_s = frac.split("/", 1)
            cur, total = int(cur_s), int(total_s)
        except ValueError:
            cur = total = None
        sm = _COPY_SIZE_RE.search(f"({size_raw})" if size_raw else line)
        if sm:
            size_mb = float(sm.group(1))
            last_start_mb = size_mb
        elif "SD→SSD" in line:
            sm2 = _COPY_SIZE_RE.search(line)
            if sm2:
                size_mb = float(sm2.group(1))
                last_start_mb = size_mb
        if ts is not None:
            started_at = ts
        in_progress = True

    if not file_name and cur is None:
        return None

    if not camera and file_name:
        camera = _camera_from_clip_name(file_name)

    avg_mbps = sum(speeds[-5:]) / len(speeds[-5:]) if speeds else None
    avg_sec = sum(ok_secs[-5:]) / len(ok_secs[-5:]) if ok_secs else None
    elapsed = ""
    if in_progress and started_at is not None:
        sec = max(0, int((datetime.now() - started_at).total_seconds()))
        elapsed = _human_etime_seconds(sec)
    elif last_ok_sec is not None and not in_progress:
        elapsed = f"{int(last_ok_sec)}s"

    eta = ""
    if avg_sec and cur is not None and total is not None and cur < total:
        remain = total - cur + (1 if in_progress else 0)
        if remain > 0:
            eta = _human_etime_seconds(int(avg_sec * remain))

    return {
        "file": file_name,
        "cur": cur,
        "total": total,
        "size_mb": size_mb,
        "camera": camera,
        "avg_mbps": avg_mbps,
        "avg_sec": avg_sec,
        "elapsed": elapsed,
        "eta": eta,
        "in_progress": in_progress,
        "active": bool(file_name) or cur is not None,
    }


def format_copy_detail(detail: dict | None) -> tuple[str, str | None]:
    """Return (short lane text, optional second detail line)."""
    if not detail:
        return "", None
    file_name = str(detail.get("file") or "").strip()
    camera = str(detail.get("camera") or "").strip()
    # Prefer short cam label on the main lane: Front / Back / Parking/Front
    cam_short = camera
    if camera.endswith("/Front"):
        cam_short = "Front"
    elif camera.endswith("/Back"):
        cam_short = "Back"
    short = file_name[:36] if file_name else ""
    if cam_short and short:
        short = f"{cam_short} {short}"
    elif cam_short:
        short = cam_short
    cur = detail.get("cur")
    total = detail.get("total")
    size_mb = detail.get("size_mb")
    avg_mbps = detail.get("avg_mbps")
    elapsed = str(detail.get("elapsed") or "").strip()
    eta = str(detail.get("eta") or "").strip()

    parts: list[str] = []
    if camera:
        parts.append(camera)
    if cur is not None and total is not None:
        parts.append(f"{cur}/{total}")
        if total > 0:
            parts.append(f"{100.0 * float(cur) / float(total):.0f}%")
    if isinstance(size_mb, (int, float)) and size_mb > 0:
        parts.append(f"{size_mb:.0f} MB")
    parts.append("SD→SSD")
    if isinstance(avg_mbps, (int, float)) and avg_mbps > 0:
        parts.append(f"{avg_mbps:.1f} MB/s")
    if elapsed:
        parts.append(elapsed if detail.get("in_progress") else f"last {elapsed}")
    if eta:
        parts.append(f"ETA {eta}")
    return short, " · ".join(parts) if parts else None


_ENCODE_LOG_RE = re.compile(
    r"Encode:.*?\]\s*"
    r"(?P<pos>[^|]+?)\s*\((?P<pct>[\d.]+)%\)\s*\|\s*"
    r"(?P<elapsed>[^|]+?)\s+elapsed\s*\|\s*"
    r"ETA\s+(?P<eta>[^|]+?)\s*\|\s*"
    r"speed\s+(?P<speed>[\d.]+x|—)",
)
_UPLOAD_LOG_RE = re.compile(
    r"Upload\s+(\S+):\s*\[.*?\]\s*"
    r"([^\|]+?)\s*\|\s*([\d.]+)\s*MB/s\s*\|\s*"
    r"([^|]+?)\s+elapsed\s*\|\s*ETA\s+([^|]+?)\s*$",
)
_ENCODING_HB_RE = re.compile(
    r"(?:…|\.\.\.) encoding \(([^,]+),\s*([\d.]+)%(?:,\s*([\d.]+)x)?\)",
)


def _parse_status_ts(st: dict | None) -> datetime | None:
    if not isinstance(st, dict):
        return None
    raw = st.get("ts")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.strip())
    except ValueError:
        return None


def _compose_log_paths(temp_dir: Path) -> list[Path]:
    """*.log under temp_dir — newest mtime first (publish_all, *_rebuild, …)."""
    ranked: list[tuple[float, Path]] = []
    try:
        for path in temp_dir.glob("*.log"):
            ranked.append((path.stat().st_mtime, path))
    except OSError:
        return []
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [path for _, path in ranked]


def _compose_log_since(st: dict | None) -> datetime | None:
    """Drop Encode lines from an earlier compose session."""
    if not isinstance(st, dict):
        return None
    phase = str(st.get("phase") or "")
    if phase not in ("compose", "upload", "stall"):
        return None
    ts = _parse_status_ts(st)
    if ts is None:
        return None
    return ts - timedelta(minutes=45)


def parse_compose_log_detail(
    temp_dir: Path | None,
    *,
    since: datetime | None = None,
) -> dict | None:
    """Last Encode: / encoding heartbeat from temp_dir *.log files."""
    if temp_dir is None:
        return None
    best: dict | None = None
    best_ts: datetime | None = None
    for path in _compose_log_paths(temp_dir):
        text = _tail_text(path, max_bytes=96_000)
        if not text:
            continue
        encode_ctx: dict = {}
        for line in text.splitlines():
            match_ts = _LOG_TS_RE.match(line)
            line_ts: datetime | None = None
            if match_ts:
                try:
                    line_ts = datetime.strptime(
                        match_ts.group(1), "%Y-%m-%d %H:%M:%S"
                    )
                except ValueError:
                    line_ts = None
            m = _ENCODE_LOG_RE.search(line)
            if m and line_ts is not None:
                speed_raw = m.group("speed")
                speed = None
                if speed_raw.endswith("x") and speed_raw != "—":
                    try:
                        speed = float(speed_raw[:-1])
                    except ValueError:
                        speed = None
                encode_ctx = {
                    "percent": float(m.group("pct")),
                    "position": m.group("pos").strip(),
                    "elapsed": m.group("elapsed").strip(),
                    "eta": m.group("eta").strip(),
                    "speed": speed,
                    "speed_unit": "x",
                    "action": "encode Front↑+Back↓",
                }
                if since is not None and line_ts < since:
                    continue
                entry = {**encode_ctx, "log_ts": line_ts, "log_file": path.name}
                if best_ts is None or line_ts >= best_ts:
                    best_ts = line_ts
                    best = entry
                continue
            m2 = _ENCODING_HB_RE.search(line)
            if m2 and line_ts is not None:
                speed = float(m2.group(3)) if m2.group(3) else None
                entry = {
                    "percent": float(m2.group(2)),
                    "position": encode_ctx.get("position"),
                    "elapsed": m2.group(1).strip(),
                    "eta": encode_ctx.get("eta"),
                    "speed": speed if speed is not None else encode_ctx.get("speed"),
                    "speed_unit": "x",
                    "action": encode_ctx.get("action") or "encode Front↑+Back↓",
                }
                if since is not None and line_ts < since:
                    continue
                entry["log_ts"] = line_ts
                entry["log_file"] = path.name
                if best_ts is None or line_ts >= best_ts:
                    best_ts = line_ts
                    best = entry
    return best


def parse_upload_log_detail(temp_dir: Path | None) -> dict | None:
    """Last Upload … MB/s line from publish_all.log."""
    if temp_dir is None:
        return None
    text = _tail_text(temp_dir / "publish_all.log", max_bytes=64_000)
    if not text:
        return None
    found: dict | None = None
    for line in text.splitlines():
        m = _UPLOAD_LOG_RE.search(line.rstrip())
        if not m:
            continue
        size_part = m.group(2).strip()
        pct_m = re.search(r"\((\d+)%\)", size_part)
        entry: dict = {
            "file": m.group(1),
            "bytes_txt": re.sub(r"\s*\(\d+%\)\s*$", "", size_part).strip(),
            "percent": float(pct_m.group(1)) if pct_m else None,
            "speed": float(m.group(3)),
            "speed_unit": "MB/s",
            "elapsed": m.group(4).strip(),
            "eta": m.group(5).strip(),
        }
        m_ts = _LOG_TS_RE.match(line)
        if m_ts:
            try:
                entry["log_ts"] = datetime.strptime(
                    m_ts.group(1), "%Y-%m-%d %H:%M:%S"
                )
            except ValueError:
                pass
        found = entry
    return found


def _log_matches_live_compose(st: dict, log_detail: dict) -> bool:
    """True when log telemetry belongs to the current compose session."""
    log_ts = log_detail.get("log_ts")
    if not isinstance(log_ts, datetime):
        return False
    st_ts = _parse_status_ts(st)
    if st_ts is not None:
        return log_ts >= st_ts - timedelta(minutes=2)
    return (datetime.now() - log_ts).total_seconds() <= 300.0


def format_compose_detail(
    st: dict | None,
    *,
    log_detail: dict | None = None,
    trip_label: str = "",
) -> tuple[str, str | None]:
    """Return (short lane text, optional second detail line) for compose."""
    st = st if isinstance(st, dict) else {}
    log_detail = log_detail or {}
    phase = str(st.get("phase") or "")
    live_compose = phase == "compose" and isinstance(st.get("percent"), (int, float))
    log_enrich = bool(log_detail) and (
        _log_matches_live_compose(st, log_detail)
        if live_compose
        else True
    )

    if live_compose:
        pct = float(st["percent"])
    elif isinstance(log_detail.get("percent"), (int, float)):
        pct = float(log_detail["percent"])
    elif isinstance(st.get("percent"), (int, float)):
        pct = float(st["percent"])
    else:
        pct = None

    out_b = st.get("output_bytes")
    speed = st.get("speed") if isinstance(st.get("speed"), (int, float)) else None
    if speed is None and log_enrich:
        speed = log_detail.get("speed")
    unit = str(
        st.get("speed_unit") or log_detail.get("speed_unit") or "x"
    )
    eta = str(st.get("eta") or (log_detail.get("eta") if log_enrich else "") or "").strip()
    elapsed = str(
        st.get("elapsed") or (log_detail.get("elapsed") if log_enrich else "") or ""
    ).strip()
    position = str(log_detail.get("position") or "").strip() if log_enrich else ""
    action = str(log_detail.get("action") or "").strip()
    detail_raw = str(st.get("detail") or "").strip()
    if not action and "Front" in detail_raw and "Back" in detail_raw:
        action = "encode Front↑+Back↓"
    elif not action:
        action = "encode Front↑+Back↓"
    record_type = str(st.get("record_type") or "").strip()
    chunk = st.get("chunk_index")
    trip = st.get("trip_index")
    trip_pct = st.get("trip_percent")
    if (
        trip_pct is None
        and log_enrich
        and isinstance(log_detail.get("percent"), (int, float))
    ):
        trip_pct = float(log_detail["percent"])

    short_bits: list[str] = []
    if isinstance(speed, (int, float)) and speed > 0:
        short_bits.append(f"{float(speed):.2f}x")
    if isinstance(pct, (int, float)):
        short_bits.append(f"{float(pct):.0f}%")
    if trip_label:
        short_bits.append(trip_label)
    short = " ".join(short_bits)

    parts: list[str] = []
    if record_type:
        parts.append(record_type)
    parts.append(action)
    if isinstance(chunk, int) and isinstance(trip, int) and (chunk or trip):
        parts.append(f"trip_{int(trip):02d}")
    if isinstance(trip_pct, (int, float)) and (
        not isinstance(pct, (int, float)) or abs(float(trip_pct) - float(pct)) > 0.5
    ):
        parts.append(f"trip {float(trip_pct):.0f}%")
    if position:
        parts.append(position)
    if isinstance(pct, (int, float)):
        parts.append(f"{float(pct):.0f}%")
    if isinstance(out_b, (int, float)) and out_b > 0:
        mb = float(out_b) / (1024 * 1024)
        if mb >= 1024:
            parts.append(f"{mb / 1024:.2f} GB")
        else:
            parts.append(f"{mb:.0f} MB")
    if isinstance(speed, (int, float)) and speed > 0:
        if unit == "x":
            parts.append(f"{float(speed):.2f}x")
        else:
            parts.append(f"{float(speed):.1f} {unit}")
    if elapsed:
        parts.append(elapsed)
    if eta:
        parts.append(f"ETA {eta}")
    detail_line = " · ".join(parts) if parts else None
    return short, detail_line


_COMPOSE_SLOTS_RE = re.compile(
    r"Slots:\s+(\d+)\s+\(missing front=(\d+),\s*back=(\d+),"
    r"\s*max pair spread=([\d.]+)s\)"
)
_COMPOSE_BLACK_RE = re.compile(
    r"Black fill:\s+front=([\d.]+)s\s+\(max ([\d.]+)s\),\s*"
    r"back=([\d.]+)s\s+\(max ([\d.]+)s\)"
)
_COMPOSE_WINDOW_RE = re.compile(
    r"Window clips:\s+front\s+(\d+)/(\d+),\s+back\s+(\d+)/(\d+)"
)
_COMPOSE_DURATION_RE = re.compile(
    r"Duration:\s+([\d.]+)\s+sec\s+\(([^)]+)\)"
)
_COMPOSE_ATTEMPT_RE = re.compile(r"Attempt:\s+(.+)$")
_COMPOSE_SYNC_RE = re.compile(r"\[sync\]\s+(.+)$")
_COMPOSE_ALIGNED_RE = re.compile(r"Aligned timeline compose")


def parse_compose_meta_from_log(temp_dir: Path | None) -> dict[str, str]:
    """Slots / black-fill / attempt / sync lines from the latest compose log."""
    if temp_dir is None:
        return {}
    meta: dict[str, str] = {}
    for path in _compose_log_paths(temp_dir)[:6]:
        text = _tail_text(path, max_bytes=120_000)
        if not text:
            continue
        found_aligned = False
        for line in text.splitlines():
            body = _split_log_ts(line)[1].strip() or line.strip()
            if _COMPOSE_ALIGNED_RE.search(body):
                found_aligned = True
                meta.clear()
                meta["mode"] = "aligned Front↑+Back↓"
            m = _COMPOSE_DURATION_RE.search(body)
            if m:
                meta["duration"] = m.group(2).strip()
            m = _COMPOSE_SLOTS_RE.search(body)
            if m:
                meta["slots"] = (
                    f"{m.group(1)} слотов · missing F={m.group(2)} B={m.group(3)} "
                    f"· spread {m.group(4)}s"
                )
            m = _COMPOSE_BLACK_RE.search(body)
            if m:
                meta["black_fill"] = (
                    f"front {m.group(1)}s (max {m.group(2)}s) · "
                    f"back {m.group(3)}s (max {m.group(4)}s)"
                )
            m = _COMPOSE_WINDOW_RE.search(body)
            if m:
                meta["window_clips"] = (
                    f"front {m.group(1)}/{m.group(2)} · "
                    f"back {m.group(3)}/{m.group(4)}"
                )
            m = _COMPOSE_ATTEMPT_RE.search(body)
            if m:
                meta["attempt"] = m.group(1).strip()
            m = _COMPOSE_SYNC_RE.search(body)
            if m:
                meta["sync"] = m.group(1).strip()
        if found_aligned or meta:
            break
    return meta


def _compose_output_size_txt(output_bytes: int | float | None) -> str:
    if not isinstance(output_bytes, (int, float)) or output_bytes <= 0:
        return ""
    mb = float(output_bytes) / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.2f} GB"
    return f"{mb:.0f} MB"


_COMPOSE_POS_CHUNK_RE = re.compile(
    r"(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?",
    re.I,
)


def _parse_compose_duration_sec(text: str | None) -> float | None:
    """Parse ``2h 01m 19s`` / ``46m 07s`` / ``12s`` → seconds."""
    if not text:
        return None
    raw = str(text).strip()
    if not raw or raw in ("—", "-"):
        return None
    m = _COMPOSE_POS_CHUNK_RE.fullmatch(raw)
    if not m:
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = int(m.group(3) or 0)
    if hours == 0 and minutes == 0 and seconds == 0 and not re.search(r"\d", raw):
        return None
    return float(hours * 3600 + minutes * 60 + seconds)


def _compose_encode_cursor_sec(
    *,
    live: dict | None,
    temp_dir: Path | None,
    trip_duration_sec: float | None,
) -> tuple[float | None, float | None]:
    """Return (position_sec, total_sec) for the live encode playhead."""
    st = live if isinstance(live, dict) else {}
    log_detail = parse_compose_log_detail(temp_dir, since=_compose_log_since(st)) or {}
    position = str(log_detail.get("position") or "").strip()
    pos_sec: float | None = None
    total_sec: float | None = None
    if "/" in position:
        left, right = position.split("/", 1)
        pos_sec = _parse_compose_duration_sec(left.strip())
        total_sec = _parse_compose_duration_sec(right.strip())
    elif position:
        pos_sec = _parse_compose_duration_sec(position)
    if total_sec is None and isinstance(trip_duration_sec, (int, float)) and trip_duration_sec > 0:
        total_sec = float(trip_duration_sec)
    if pos_sec is None and isinstance(st.get("percent"), (int, float)) and total_sec:
        pos_sec = max(0.0, min(total_sec, float(st["percent"]) / 100.0 * total_sec))
    elif pos_sec is None and isinstance(log_detail.get("percent"), (int, float)) and total_sec:
        pos_sec = max(
            0.0, min(total_sec, float(log_detail["percent"]) / 100.0 * total_sec)
        )
    return pos_sec, total_sec


def _compose_source_windows(
    live: dict | None,
    rows: list | None,
) -> tuple[str, list[tuple], float | None]:
    """(record_type, trip windows, trip_duration_sec) for active compose."""
    st = live if isinstance(live, dict) else {}
    record_type = str(st.get("record_type") or "")
    chunk_index = int(st.get("chunk_index") or 0)
    trip_index = int(st.get("trip_index") or 0)
    windows: list[tuple] = []
    trip_dur: float | None = None
    for row in rows or []:
        rt = str(_row_field_safe(row, "record_type") or "")
        if record_type and rt != record_type:
            continue
        ci = int(_row_field_safe(row, "chunk_index") or 0)
        if chunk_index and ci != chunk_index:
            continue
        ti = int(_row_field_safe(row, "trip_index") or 0)
        if trip_index and ti and ti != trip_index:
            continue
        start = _row_field_safe(row, "trip_start")
        end = _row_field_safe(row, "trip_end")
        if start is not None and end is not None:
            windows.append((start, end))
            if not record_type:
                record_type = rt
            try:
                dur = (end - start).total_seconds()
                if dur > 0:
                    trip_dur = (trip_dur or 0.0) + float(dur)
            except Exception:
                pass
        dur_row = _row_field_safe(row, "duration_sec")
        if trip_dur is None and isinstance(dur_row, (int, float)) and dur_row > 0:
            trip_dur = float(dur_row)
    return record_type, windows, trip_dur


def _source_work_state(
    *,
    merge_start: object,
    merge_end: object,
    trip_start: object | None,
    pos_sec: float | None,
    encoding: bool,
) -> tuple[bool, str, str]:
    """Return (active, proc_label, work: encoding|done|queued|source)."""
    if not encoding or pos_sec is None or trip_start is None:
        return False, "в окне", "source"
    try:
        from datetime import timedelta

        cursor = trip_start + timedelta(seconds=max(0.0, float(pos_sec)))
        # merge_end from filename is exclusive-ish; keep a small pad.
        if merge_end <= cursor:
            return False, "готово", "done"
        if merge_start <= cursor < merge_end:
            return True, "сейчас encode", "encoding"
        return False, "очередь", "queued"
    except Exception:
        return False, "в окне", "source"


def _compose_panel_filemap(
    *,
    temp_dir: Path | None,
    video_dir: Path | None = None,
    live: dict | None,
    rows: list | None,
    types: list[str] | None,
) -> dict:
    """Compose panel map: source merges (Front/Back) + output trip_*.mp4."""
    empty: dict = {
        "files": 0,
        "size": "—",
        "groups": [],
        "counts": {},
        "sources": {
            "files": 0,
            "size": "—",
            "groups": [],
            "counts": {},
            "current": [],
            "cursor_sec": None,
        },
        "outputs": {"files": 0, "size": "—", "groups": [], "counts": {}},
    }
    type_list = list(types) if types else ["Normal", "Event", "Parking"]
    try:
        from autopilot_file_map import (
            _composed_windows,
            _host_compose_groups,
            _host_merged_groups,
            _in_window,
            _merge_window,
            _uploaded_windows,
        )
        from import_70mai import format_file_size
    except ImportError:
        return empty

    live_dict = live if isinstance(live, dict) else {}
    row_list = rows or []
    phase = str(live_dict.get("phase") or "")
    encoding = phase in ("compose", "stall")

    # --- outputs: trip_*.mp4 (during encode: only the live trip, one 2cam file) ---
    out_files, out_bytes, out_groups = 0, 0, []
    if temp_dir is not None:
        try:
            out_files, out_bytes, out_groups = _host_compose_groups(
                temp_dir,
                type_list,
                rows=row_list,
                live=live_dict,
            )
        except Exception:
            out_files, out_bytes, out_groups = 0, 0, []
    live_trip = int(live_dict.get("trip_index") or 0)
    live_rt = str(live_dict.get("record_type") or "")
    live_chunk = int(live_dict.get("chunk_index") or 0)
    if encoding and live_trip > 0 and live_rt and live_chunk > 0:
        focused: list[dict] = []
        focus_files = 0
        for group in out_groups:
            blocks = [
                b
                for b in (group.get("blocks") or [])
                if int(b.get("chunk") or 0) == live_chunk
                and int(b.get("trip") or 0) == live_trip
            ]
            if not blocks:
                continue
            focus_files += len(blocks)
            focused.append({**group, "count": len(blocks), "blocks": blocks})
        out_groups = focused
        out_files = focus_files
        try:
            from publish_paths import resolve_compose_trip_path

            p = resolve_compose_trip_path(temp_dir, live_rt, live_chunk, live_trip)
            out_bytes = p.stat().st_size if p.is_file() else 0
        except OSError:
            out_bytes = 0
    out_counts: dict[str, int] = {}
    for group in out_groups:
        for block in group.get("blocks") or []:
            st = str(block.get("st") or "")
            if st:
                out_counts[st] = out_counts.get(st, 0) + 1
    outputs = {
        "files": int(out_files),
        "size": format_file_size(out_bytes) if out_bytes else "—",
        "groups": out_groups,
        "counts": out_counts,
    }

    # --- sources: merged Front/Back for the compose window ---
    src_groups: list[dict] = []
    src_files = 0
    src_counts: dict[str, int] = {}
    current_names: list[str] = []
    cursor_sec: float | None = None
    if video_dir is not None:
        try:
            composed = _composed_windows(
                temp_dir, video_dir, None, type_list, rows=row_list
            )
            uploaded = _uploaded_windows(row_list)
            _all_n, all_merged = _host_merged_groups(
                video_dir,
                type_list,
                composed=composed,
                uploaded=uploaded,
            )
            focus_rt, windows, trip_dur = _compose_source_windows(
                live_dict, row_list
            )
            cursor_sec, _total = _compose_encode_cursor_sec(
                live=live_dict,
                temp_dir=temp_dir,
                trip_duration_sec=trip_dur,
            )
            trip_start = windows[0][0] if windows else None
            for group in all_merged:
                rt = str(group.get("record_type") or "")
                if focus_rt and rt != focus_rt:
                    continue
                blocks_out: list[dict] = []
                for block in group.get("blocks") or []:
                    name = str(block.get("n") or "")
                    merge_win = _merge_window(rt, name) if name else None
                    in_src = False
                    if windows and merge_win:
                        mid = merge_win[0] + (merge_win[1] - merge_win[0]) / 2
                        in_src = _in_window(mid, windows)
                    if windows and not in_src:
                        continue
                    entry = dict(block)
                    if merge_win:
                        active, proc, work = _source_work_state(
                            merge_start=merge_win[0],
                            merge_end=merge_win[1],
                            trip_start=trip_start,
                            pos_sec=cursor_sec,
                            encoding=encoding,
                        )
                        entry["active"] = active
                        entry["proc"] = proc
                        entry["work"] = work
                        if active:
                            current_names.append(name)
                    else:
                        entry["active"] = False
                        entry["proc"] = "в окне"
                        entry["work"] = "source"
                    blocks_out.append(entry)
                    src_files += 1
                    st = str(entry.get("st") or "")
                    if st:
                        src_counts[st] = src_counts.get(st, 0) + 1
                if blocks_out:
                    # Keep timeline order within camera.
                    blocks_out.sort(key=lambda b: str(b.get("t") or "") + str(b.get("n") or ""))
                    src_groups.append(
                        {
                            "record_type": rt,
                            "camera": group.get("camera"),
                            "count": len(blocks_out),
                            "blocks": blocks_out,
                            "kind": "source",
                        }
                    )
        except Exception:
            src_groups = []
            current_names = []
            cursor_sec = None

    sources = {
        "files": src_files,
        "size": "—",
        "groups": src_groups,
        "counts": src_counts,
        "current": current_names,
        "cursor_sec": cursor_sec,
    }

    counts: dict[str, int] = {}
    for bucket in (src_counts, out_counts):
        for key, val in bucket.items():
            counts[key] = counts.get(key, 0) + val

    combined: list[dict] = []
    for g in src_groups:
        combined.append({**g, "kind": "source"})
    for g in out_groups:
        combined.append({**g, "kind": "output", "camera": "2cam MP4"})

    return {
        "files": int(out_files) + int(src_files),
        "size": outputs["size"],
        "groups": combined,
        "counts": counts,
        "sources": sources,
        "outputs": outputs,
    }


def build_compose_panel(
    *,
    temp_dir: Path | None,
    live: dict | None,
    processes: list | None = None,
    rows: list | None = None,
    types: list[str] | None = None,
    video_dir: Path | None = None,
) -> dict:
    """Structured compose block for the web Dashboard («Compose» panel)."""
    st = live if isinstance(live, dict) else {}
    phase = str(st.get("phase") or "")
    procs = processes or []
    compose_alive = False
    proc_info: dict | None = None
    for proc in procs:
        role = (
            str(getattr(proc, "role", None) or "")
            if not isinstance(proc, dict)
            else str(proc.get("role") or "")
        )
        tip = (
            str(getattr(proc, "tip", None) or "")
            if not isinstance(proc, dict)
            else str(proc.get("tip") or "")
        )
        if role == "compose" or (role == "ffmpeg" and "encode" in tip):
            compose_alive = True
            pid = (
                getattr(proc, "pid", None)
                if not isinstance(proc, dict)
                else proc.get("pid")
            )
            up = (
                getattr(proc, "etime_sec", None)
                if not isinstance(proc, dict)
                else proc.get("uptime_sec")
            )
            proc_info = {
                "role": role,
                "pid": pid,
                "uptime": (
                    _human_etime_seconds(int(up))
                    if isinstance(up, (int, float)) and up >= 0
                    else ""
                ),
                "tip": tip[:80],
            }
            break

    filemap = _compose_panel_filemap(
        temp_dir=temp_dir,
        video_dir=video_dir,
        live=st,
        rows=rows,
        types=types,
    )
    active = phase in ("compose", "stall") or compose_alive
    if not active:
        return {
            "active": False,
            "phase": "",
            "stalled": False,
            "title": "compose",
            "percent": None,
            "position": "",
            "speed": "",
            "eta": "",
            "elapsed": "",
            "output_bytes": None,
            "output_size": "",
            "output_path": "",
            "detail": "",
            "short": "",
            "meta": {},
            "process": proc_info,
            "log_lines": [],
            "rows": [],
            "filemap": filemap,
        }

    log_detail = parse_compose_log_detail(temp_dir, since=_compose_log_since(st))
    trip_idx = st.get("trip_index")
    trip_label = (
        f"trip_{int(trip_idx):02d}"
        if isinstance(trip_idx, int) and trip_idx > 0
        else ""
    )
    short, detail_line = format_compose_detail(
        st, log_detail=log_detail, trip_label=trip_label
    )
    meta = parse_compose_meta_from_log(temp_dir)

    record_type = str(st.get("record_type") or "").strip()
    chunk = st.get("chunk_index")
    title_bits: list[str] = []
    if rows:
        for row in rows:
            rt = str(_row_field_safe(row, "record_type") or "")
            ci = _row_field_safe(row, "chunk_index")
            if rt == record_type and ci == chunk:
                disp = _row_field_safe(row, "chunk_display_index")
                total = _row_field_safe(row, "chunk_total")
                if isinstance(disp, int) and isinstance(total, int) and disp and total:
                    title_bits.append(f"р{disp}/{total}")
                break
    if record_type:
        title_bits.append(record_type)
    if trip_label:
        title_bits.append(trip_label)
    title = " · ".join(title_bits) if title_bits else "compose"

    pct = None
    if isinstance(st.get("percent"), (int, float)):
        pct = float(st["percent"])
    elif log_detail and isinstance(log_detail.get("percent"), (int, float)):
        pct = float(log_detail["percent"])

    speed = st.get("speed") if isinstance(st.get("speed"), (int, float)) else None
    if speed is None and log_detail:
        speed = log_detail.get("speed")
    speed_txt = ""
    if isinstance(speed, (int, float)) and speed > 0:
        unit = str(st.get("speed_unit") or (log_detail or {}).get("speed_unit") or "x")
        speed_txt = f"{float(speed):.2f}x" if unit == "x" else f"{float(speed):.1f} {unit}"

    eta = str(st.get("eta") or (log_detail or {}).get("eta") or "").strip()
    elapsed = str(st.get("elapsed") or (log_detail or {}).get("elapsed") or "").strip()
    position = str((log_detail or {}).get("position") or "").strip()
    out_b = st.get("output_bytes")
    out_size = _compose_output_size_txt(out_b)
    stalled = bool(st.get("stalled")) or phase == "stall"

    out_path = ""
    if (
        temp_dir is not None
        and record_type
        and isinstance(chunk, int)
        and isinstance(trip_idx, int)
        and trip_idx > 0
    ):
        try:
            path = resolve_compose_trip_path(
                temp_dir, record_type, int(chunk), int(trip_idx)
            )
            out_path = str(path) if path else ""
            if path and path.is_file() and not out_size:
                out_size = _compose_output_size_txt(path.stat().st_size)
                out_b = path.stat().st_size
        except OSError:
            pass

    log_lines: list[str] = []
    if temp_dir is not None:
        for line in collect_live_log_lines(temp_dir, limit=6):
            low = line.lower()
            if any(
                tok in low
                for tok in (
                    "encode",
                    "encoding",
                    "compose",
                    "slots:",
                    "black fill",
                    "[sync]",
                    "aligned",
                    "attempt:",
                    "window clips",
                    "front lane",
                    "back lane",
                )
            ):
                log_lines.append(line)
        if not log_lines:
            log_lines = collect_live_log_lines(temp_dir, limit=3)

    rows_kv: list[dict[str, str]] = []
    if isinstance(pct, (int, float)):
        rows_kv.append({"k": "Прогресс", "v": f"{pct:.0f}%"})
    if position:
        rows_kv.append({"k": "Позиция", "v": position})
    if speed_txt:
        rows_kv.append({"k": "Скорость", "v": speed_txt})
    if elapsed:
        rows_kv.append({"k": "Прошло", "v": elapsed})
    if eta:
        rows_kv.append({"k": "ETA", "v": eta})
    if out_size:
        rows_kv.append({"k": "Файл", "v": out_size})
    if meta.get("duration"):
        rows_kv.append({"k": "Длительность", "v": meta["duration"]})
    if meta.get("mode"):
        rows_kv.append({"k": "Режим", "v": meta["mode"]})
    if meta.get("slots"):
        rows_kv.append({"k": "Слоты", "v": meta["slots"]})
    if meta.get("black_fill"):
        rows_kv.append({"k": "Black fill", "v": meta["black_fill"]})
    if meta.get("window_clips"):
        rows_kv.append({"k": "Клипы окна", "v": meta["window_clips"]})
    if meta.get("attempt"):
        rows_kv.append({"k": "Попытка", "v": meta["attempt"]})
    if meta.get("sync"):
        rows_kv.append({"k": "Sync", "v": meta["sync"]})
    if proc_info and proc_info.get("pid"):
        up = proc_info.get("uptime") or ""
        rows_kv.append(
            {
                "k": "Процесс",
                "v": f"{proc_info['role']} pid {proc_info['pid']}"
                + (f" · {up}" if up else ""),
            }
        )
    if out_path:
        rows_kv.append({"k": "Выход", "v": out_path})
    if detail_line and not any(r["v"] == detail_line for r in rows_kv):
        rows_kv.insert(0, {"k": "Сводка", "v": detail_line})

    return {
        "active": True,
        "phase": "stall" if stalled else "compose",
        "stalled": stalled,
        "title": title,
        "percent": pct,
        "position": position,
        "speed": speed_txt,
        "eta": eta,
        "elapsed": elapsed,
        "output_bytes": int(out_b) if isinstance(out_b, (int, float)) else None,
        "output_size": out_size,
        "output_path": out_path,
        "detail": detail_line or short or "",
        "short": short,
        "meta": meta,
        "process": proc_info,
        "log_lines": log_lines,
        "rows": rows_kv,
        "filemap": filemap,
    }


_UPLOAD_YOUTUBE_TITLE_RE = re.compile(
    r"YouTube:\s+(.+?)\s+\((\d+)\s+clip",
)
_UPLOADING_FILE_RE = re.compile(
    r"Uploading:\s+(\S+)\s+\(([^)]+)\)\s+[—\-]\s+(.+)$",
)
_UPLOADED_URL_RE = re.compile(
    r"Uploaded:\s+(https://youtu\.be/[A-Za-z0-9_-]+)",
)
_QUOTA_NOTE_BODY_RE = re.compile(r"QUOTA NOTE:\s*(.+)$")
_UPLOAD_RESUME_RE = re.compile(
    r"(resum(?:e|ing|ed)|session_resumed|--resume-upload)",
    re.I,
)


def parse_upload_meta_from_log(temp_dir: Path | None) -> dict[str, str]:
    """Title / size / resume / URL / quota from the latest upload log + diag."""
    if temp_dir is None:
        return {}
    meta: dict[str, str] = {}
    text = _tail_text(temp_dir / "publish_all.log", max_bytes=120_000)
    if text:
        for line in text.splitlines():
            body = _split_log_ts(line)[1].strip() or line.strip()
            m = _UPLOAD_YOUTUBE_TITLE_RE.search(body)
            if m:
                meta["title"] = m.group(1).strip()[:80]
                meta["clips"] = f"{m.group(2)} clip(s)"
            m = _UPLOADING_FILE_RE.search(body)
            if m:
                meta["file"] = m.group(1).strip()
                meta["file_size"] = m.group(2).strip()
                if not meta.get("title"):
                    meta["title"] = m.group(3).strip()[:80]
            m = _UPLOADED_URL_RE.search(body)
            if m:
                meta["youtube_url"] = m.group(1).strip()
            m = _QUOTA_NOTE_BODY_RE.search(body)
            if m:
                meta["quota"] = m.group(1).strip()[:120]
            if _UPLOAD_RESUME_RE.search(body) and "resume" not in meta:
                meta["resume"] = "resume / session"
    diag_path = temp_dir / "youtube_upload.diag.jsonl"
    if diag_path.is_file():
        try:
            raw = _tail_text(diag_path, max_bytes=64_000)
        except OSError:
            raw = ""
        for line in reversed(raw.splitlines() if raw else []):
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(event, dict):
                continue
            kind = str(event.get("event") or "")
            if kind == "upload_start":
                title = str(event.get("title") or "").strip()
                if title and not meta.get("title"):
                    meta["title"] = title[:80]
                if event.get("resume"):
                    meta["resume"] = "resume session"
                chunk_b = event.get("chunk_bytes")
                if isinstance(chunk_b, (int, float)) and chunk_b > 0:
                    mb = float(chunk_b) / (1024 * 1024)
                    meta["chunk"] = (
                        f"{mb:.0f} MB" if mb >= 1 else f"{int(chunk_b)} B"
                    )
                size_b = event.get("size_bytes")
                if isinstance(size_b, (int, float)) and size_b > 0 and not meta.get(
                    "file_size"
                ):
                    meta["file_size"] = _compose_output_size_txt(size_b)
                break
            if kind == "session_resumed":
                meta["resume"] = "session resumed"
                pct = event.get("progress_pct")
                if isinstance(pct, (int, float)):
                    meta["resume"] = f"session resumed @ {float(pct):.0f}%"
                break
            if kind == "upload_success":
                vid = str(event.get("video_id") or "").strip()
                if vid and not meta.get("youtube_url"):
                    meta["youtube_url"] = f"https://youtu.be/{vid}"
                avg = event.get("avg_throughput_mbps")
                if isinstance(avg, (int, float)) and avg > 0:
                    meta["avg_speed"] = f"{float(avg):.1f} MB/s avg"
                break
    try:
        from runtime_config import get_runtime_config

        privacy = str(
            (get_runtime_config().get("autopilot") or {}).get("privacy") or ""
        ).strip()
        if privacy:
            meta.setdefault("privacy", privacy)
    except Exception:
        pass
    return meta


def _resolve_upload_mp4(
    temp_dir: Path | None,
    record_type: str,
    chunk_index: int,
    trip_index: int = 0,
) -> Path | None:
    """Prefer chunk ``part_NN.mp4`` (YouTube unit); else trip_NN.mp4."""
    if temp_dir is None or not record_type or chunk_index <= 0:
        return None
    from publish_paths import compose_part_path

    part = compose_part_path(temp_dir, record_type, chunk_index)
    try:
        if part.is_file() and part.stat().st_size > 0:
            return part
    except OSError:
        pass
    if trip_index > 0:
        trip = resolve_compose_trip_path(
            temp_dir, record_type, chunk_index, trip_index
        )
        try:
            if trip.is_file() and trip.stat().st_size > 0:
                return trip
        except OSError:
            pass
    return part if part else None


def _upload_diag_progress(temp_dir: Path | None) -> dict | None:
    """Latest in-flight upload progress from youtube_upload.diag.jsonl."""
    if temp_dir is None:
        return None
    path = temp_dir / "youtube_upload.diag.jsonl"
    if not path.is_file():
        return None
    try:
        raw = _tail_text(path, max_bytes=96_000)
    except OSError:
        return None
    best: dict | None = None
    for line in raw.splitlines() if raw else []:
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        kind = str(event.get("event") or "")
        if kind in ("chunk_ok", "session_resumed", "upload_start"):
            best = event
        elif kind in ("upload_success", "error"):
            best = None
    if not best:
        return None
    ts_raw = str(best.get("ts") or "")
    log_ts: datetime | None = None
    if ts_raw:
        try:
            parsed = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                log_ts = parsed.astimezone().replace(tzinfo=None)
            else:
                log_ts = parsed
        except ValueError:
            log_ts = None
    video_path = str(best.get("video_path") or "")
    file_name = Path(video_path).name if video_path else ""
    pct = best.get("progress_pct")
    speed = best.get("throughput_mbps")
    offset = best.get("offset_bytes")
    size = best.get("size_bytes")
    bytes_txt = ""
    if isinstance(offset, (int, float)) and isinstance(size, (int, float)) and size > 0:
        bytes_txt = (
            f"{_compose_output_size_txt(offset)}/"
            f"{_compose_output_size_txt(size)}"
        )
    elif isinstance(offset, (int, float)) and offset > 0:
        bytes_txt = _compose_output_size_txt(offset)
    return {
        "file": file_name,
        "percent": float(pct) if isinstance(pct, (int, float)) else None,
        "speed": float(speed) if isinstance(speed, (int, float)) else None,
        "speed_unit": "MB/s",
        "bytes_txt": bytes_txt,
        "log_ts": log_ts,
        "event": str(best.get("event") or ""),
    }


def _chunk_marked_uploaded_in_rows(
    rows: list | None, record_type: str, chunk_index: int
) -> bool:
    if not rows:
        return False
    chunk_rows = [
        r
        for r in rows
        if str(_row_field_safe(r, "record_type") or "") == record_type
        and int(_row_field_safe(r, "chunk_index") or 0) == int(chunk_index)
    ]
    if not chunk_rows:
        return False
    return all(
        str(_row_field_safe(r, "status") or "") in ("done", "uploaded")
        for r in chunk_rows
    )


def discover_upload_queue_from_disk(
    temp_dir: Path | None,
    *,
    types: list[str] | None,
    rows: list | None,
) -> list[dict[str, Any]]:
    """Pending ``part_NN.mp4`` on SSD (dashboard without publish_all worker)."""
    if temp_dir is None or not temp_dir.is_dir():
        return []
    try:
        from import_70mai import format_file_size
        from publish_paths import compose_part_path
    except ImportError:
        return []

    type_list = list(types or ["Normal", "Event", "Parking"])
    out: list[dict[str, Any]] = []
    for rt in type_list:
        for ci in range(1, 256):
            part = compose_part_path(temp_dir, rt, ci)
            if not part.is_file():
                if ci > 32 and not (temp_dir / rt).is_dir():
                    break
                continue
            try:
                size_b = part.stat().st_size
            except OSError:
                continue
            if size_b < 1_000_000:
                continue
            if _chunk_marked_uploaded_in_rows(rows, rt, ci):
                continue
            out.append(
                {
                    "record_type": rt,
                    "chunk_index": ci,
                    "part": part.name,
                    "size": format_file_size(size_b) if size_b else "—",
                    "path": str(part),
                }
            )
    return out


def build_upload_panel_flow(
    *,
    phase: str,
    upload_alive: bool,
    upload_queue: list[dict[str, Any]],
    uploading_job: dict[str, Any] | None,
    live: dict | None,
) -> dict[str, Any]:
    """Mini process diagram: queue → OAuth → PUT → YouTube (Upload panel)."""
    st = live if isinstance(live, dict) else {}
    qn = len(upload_queue)
    up = uploading_job if isinstance(uploading_job, dict) else {}
    up_rt = str(up.get("record_type") or st.get("record_type") or "").strip()
    up_ci = int(up.get("chunk_index") or st.get("chunk_index") or 0)
    title = "Upload worker"
    if up_rt and up_ci:
        title = f"{up_rt} part_{up_ci:02d}"
    elif qn:
        first = upload_queue[0]
        title = f"очередь · {first.get('part')} ({qn})"

    pct = st.get("percent")
    pct_f = float(pct) if isinstance(pct, (int, float)) else None
    detail_put = str(st.get("detail") or "").strip()
    speed = st.get("speed")
    speed_txt = ""
    if isinstance(speed, (int, float)) and float(speed) > 0:
        unit = str(st.get("speed_unit") or "MB/s")
        speed_txt = f"{float(speed):.1f} {unit}"
    eta = str(st.get("eta") or "").strip()

    oauth_now = phase == "oauth"
    put_now = upload_alive and phase in ("upload", "oauth") and not oauth_now
    if upload_alive and phase == "oauth":
        put_now = False

    done_put = pct_f is not None and pct_f >= 99.5
    publish_now = upload_alive and done_put

    def _node(
        node_id: str,
        label: str,
        purpose: str,
        flow: str,
        state: str,
        *,
        detail: str = "",
        arrow: str = "",
        files_n: int | None = None,
        speed_n: str = "",
        eta_n: str = "",
    ) -> dict[str, Any]:
        n: dict[str, Any] = {
            "id": node_id,
            "label": label,
            "purpose": purpose,
            "flow": flow,
            "state": state,
            "passed": {"clips": 0, "bytes": 0, "label": ""},
        }
        if detail:
            n["detail"] = detail
        if arrow:
            n["arrow_after"] = arrow
        if files_n is not None and files_n > 0:
            n["files_in"] = files_n
            n["files_out"] = files_n
        if speed_n:
            n["speed"] = speed_n
        if eta_n:
            n["eta"] = eta_n
        return n

    if not qn and not upload_alive:
        return {"title": "Upload", "nodes": [], "idle": True}

    queue_state = "active"
    if put_now or oauth_now or publish_now:
        queue_state = "done"
    elif not qn:
        queue_state = "wait"

    oauth_state = "wait"
    if oauth_now:
        oauth_state = "active"
    elif put_now or publish_now or done_put:
        oauth_state = "done"

    put_state = "wait"
    if put_now:
        put_state = "active"
    elif publish_now or (done_put and not upload_alive):
        put_state = "done"

    pub_state = "wait"
    if publish_now:
        pub_state = "active"
    elif not upload_alive and done_put:
        pub_state = "done"

    queue_detail = ""
    if qn:
        queue_detail = ", ".join(str(q.get("part") or "") for q in upload_queue[:4])
        if qn > 4:
            queue_detail += f" … (+{qn - 4})"

    nodes = [
        _node(
            "queue",
            "очередь",
            "part MP4 на SSD",
            f"{qn} файл(ов)" if qn else "—",
            queue_state,
            detail=queue_detail,
            arrow="ждёт worker",
            files_n=qn or None,
        ),
        _node(
            "oauth",
            "OAuth",
            "токен YouTube",
            "Google → API",
            oauth_state,
            arrow="resumable",
        ),
        _node(
            "put",
            "PUT",
            "заливка 256 MB chunk",
            "Mac → YouTube",
            put_state,
            detail=detail_put[:120] if put_now else "",
            speed_n=speed_txt if put_now else "",
            eta_n=eta if put_now else "",
            arrow="metadata",
            files_n=1 if (put_now or publish_now) else None,
        ),
        _node(
            "yt",
            "YouTube",
            "playlist + title",
            "publish API",
            pub_state,
            detail=(
                "ждём processing (duration)"
                if pub_state == "active"
                else ""
            ),
            files_n=1 if pub_state == "done" else None,
        ),
    ]
    idle = not upload_alive and qn == 0
    return {"title": title, "nodes": nodes, "idle": idle}


def _upload_panel_filemap(
    *,
    temp_dir: Path | None,
    live: dict | None,
    rows: list | None,
    types: list[str] | None,
    uploading: bool = False,
    upload_queue: list[dict[str, Any]] | None = None,
    uploading_job: dict[str, Any] | None = None,
) -> dict:
    """Upload panel map: queued ``part_NN.mp4`` (+ active) → YouTube."""
    empty: dict = {
        "files": 0,
        "size": "—",
        "groups": [],
        "counts": {},
        "sources": {
            "files": 0,
            "size": "—",
            "groups": [],
            "counts": {},
            "current": [],
        },
        "outputs": {"files": 0, "size": "—", "groups": [], "counts": {}},
    }
    del rows, types
    try:
        from import_70mai import format_file_size
    except ImportError:
        return empty

    live_dict = live if isinstance(live, dict) else {}
    pct = live_dict.get("percent")
    pct_f = float(pct) if isinstance(pct, (int, float)) else None
    file_hint = str(live_dict.get("upload_file") or "").strip()
    up_job = uploading_job if isinstance(uploading_job, dict) else {}

    items = list(upload_queue or [])
    if not items and temp_dir is not None:
        live_rt = str(live_dict.get("record_type") or "")
        live_chunk = int(live_dict.get("chunk_index") or 0)
        live_trip = int(live_dict.get("trip_index") or 0)
        path: Path | None = None
        if file_hint:
            for rt in ("Normal", "Event", "Parking"):
                cand = temp_dir / rt / file_hint
                try:
                    if cand.is_file() and cand.stat().st_size > 0:
                        path = cand
                        live_rt = live_rt or rt
                        break
                except OSError:
                    continue
        if path is None:
            path = _resolve_upload_mp4(temp_dir, live_rt, live_chunk, live_trip)
        if path is not None and path.is_file():
            try:
                size_b = path.stat().st_size
            except OSError:
                size_b = 0
            m_part = re.match(r"part_(\d+)\.mp4$", path.name, re.I)
            items = [
                {
                    "record_type": live_rt or "Normal",
                    "chunk_index": int(m_part.group(1)) if m_part else live_chunk,
                    "part": path.name,
                    "size": format_file_size(size_b) if size_b else "—",
                    "path": str(path),
                }
            ]

    if not items:
        return empty

    def _is_active_item(it: dict[str, Any]) -> bool:
        rt = str(it.get("record_type") or "")
        ci = int(it.get("chunk_index") or 0)
        if file_hint and str(it.get("part") or "") == file_hint:
            return bool(uploading)
        if up_job:
            return (
                rt == str(up_job.get("record_type") or "")
                and ci == int(up_job.get("chunk_index") or 0)
            )
        return False

    src_groups: list[dict[str, Any]] = []
    yt_groups: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    current: list[str] = []
    total_b = 0

    by_rt: dict[str, list[dict[str, Any]]] = {}
    for it in items:
        rt = str(it.get("record_type") or "Normal")
        by_rt.setdefault(rt, []).append(it)

    for rt, rt_items in by_rt.items():
        src_blocks: list[dict[str, Any]] = []
        yt_blocks: list[dict[str, Any]] = []
        for it in sorted(rt_items, key=lambda x: int(x.get("chunk_index") or 0)):
            name = str(it.get("part") or "")
            ci = int(it.get("chunk_index") or 0)
            size_txt = str(it.get("size") or "—")
            active_item = _is_active_item(it)
            if active_item and uploading:
                if pct_f is None or pct_f < 99.5:
                    work = "uploading"
                else:
                    work = "done"
                current.append(name)
            else:
                work = "queued"
            st = "uploaded" if work == "done" else "composed"
            counts[st] = counts.get(st, 0) + 1
            try:
                pth = Path(str(it.get("path") or ""))
                if pth.is_file():
                    total_b += pth.stat().st_size
            except OSError:
                pass
            block = {
                "n": name,
                "t": f"р{ci}",
                "s": size_txt,
                "st": st,
                "active": active_item and work == "uploading",
                "proc": (
                    "сейчас upload"
                    if work == "uploading"
                    else ("в очереди" if work == "queued" else "")
                ),
                "work": work,
                "chunk": ci,
                "trip": 0,
            }
            src_blocks.append(block)
            yt_blocks.append(
                {
                    **block,
                    "proc": "YouTube" if work == "uploading" else "",
                    "active": block["active"],
                }
            )
        src_groups.append(
            {
                "record_type": rt,
                "camera": "part MP4",
                "count": len(src_blocks),
                "blocks": src_blocks,
                "kind": "source",
            }
        )
        yt_groups.append(
            {
                "record_type": rt,
                "camera": "YouTube",
                "count": len(yt_blocks),
                "blocks": yt_blocks,
                "kind": "output",
            }
        )

    size_total = format_file_size(total_b) if total_b else "—"
    n_files = sum(len(g["blocks"]) for g in src_groups)
    sources = {
        "files": n_files,
        "size": size_total,
        "groups": src_groups,
        "counts": dict(counts),
        "current": current,
    }
    outputs = {
        "files": n_files,
        "size": size_total,
        "groups": yt_groups,
        "counts": dict(counts),
    }
    return {
        "files": n_files * 2,
        "size": size_total,
        "groups": src_groups + yt_groups,
        "counts": counts,
        "sources": sources,
        "outputs": outputs,
    }


def _resolve_upload_wait_reason(
    *,
    live: dict,
    upload_st: dict,
    queue_snap: dict | None,
    pct: float | None,
    youtube_url: str,
    speed_txt: str,
    temp_dir: Path | None,
    log_lines: list[str],
) -> str:
    """Human reason when upload looks idle/hung at 100% or prep pauses."""
    reason = str(
        live.get("reason") or upload_st.get("reason") or ""
    ).strip()
    if reason:
        return reason[:160]
    snap_reason = ""
    if isinstance(queue_snap, dict):
        snap_reason = str(queue_snap.get("wait_reason") or "").strip()
    detail = str(live.get("detail") or upload_st.get("detail") or "").strip()
    low_detail = detail.lower()
    if "processing" in low_detail or "ждём youtube" in low_detail:
        return detail[:160]
    for line in reversed(log_lines[-8:]):
        body = _split_log_ts(line)[1].strip() or line.strip()
        low = body.lower()
        if "youtube processing" in low:
            return body[:160]
        if "[prep] pause" in low or "waiting upload worker" in low:
            return body[:160]
    if snap_reason:
        return snap_reason[:160]
    # Heuristic: bytes done + URL, bar frozen at ETA 0 → post-PUT finalize.
    eta_raw = str(
        live.get("eta") or upload_st.get("eta") or ""
    ).strip().lower()
    eta_done = eta_raw in ("", "0s", "0", "—", "-", "0 sec")
    if (
        isinstance(pct, (int, float))
        and float(pct) >= 99.5
        and youtube_url
        and (not speed_txt or eta_done)
    ):
        return "байты залиты — ждём YouTube processing (duration / playlist)"
    return ""


def build_upload_panel(
    *,
    temp_dir: Path | None,
    live: dict | None,
    processes: list | None = None,
    rows: list | None = None,
    types: list[str] | None = None,
) -> dict:
    """Structured YouTube upload block for the web Dashboard («Upload» panel).

    Stays active during prefetch import∥upload: status.json may say ``import``
    while ``publish_70mai --upload-only`` still pushes ``part_NN.mp4``.
    """
    queue_snap: dict | None = None
    if temp_dir is not None:
        try:
            from publish_all_70mai import read_upload_queue_snapshot

            queue_snap = read_upload_queue_snapshot(temp_dir)
        except Exception:
            queue_snap = None
    uploading_job = (
        queue_snap.get("uploading") if isinstance(queue_snap, dict) else None
    )
    upload_queue = (
        list(queue_snap.get("queue") or [])
        if isinstance(queue_snap, dict)
        else []
    )
    if not upload_queue:
        upload_queue = discover_upload_queue_from_disk(
            temp_dir, types=types, rows=rows
        )
    st = live if isinstance(live, dict) else {}
    phase = str(st.get("phase") or "")
    procs = processes or []
    upload_only_proc = False
    proc_info: dict | None = None
    publish_cmd = ""
    ffmpeg_encode = False
    for proc in procs:
        role = (
            str(getattr(proc, "role", None) or "")
            if not isinstance(proc, dict)
            else str(proc.get("role") or "")
        )
        tip = (
            str(getattr(proc, "tip", None) or "")
            if not isinstance(proc, dict)
            else str(proc.get("tip") or "")
        )
        cmd = (
            str(getattr(proc, "command", None) or "")
            if not isinstance(proc, dict)
            else str(proc.get("command") or "")
        )
        if role == "ffmpeg" and "encode" in tip:
            ffmpeg_encode = True
        if role != "publish":
            continue
        pid = (
            getattr(proc, "pid", None)
            if not isinstance(proc, dict)
            else proc.get("pid")
        )
        up = (
            getattr(proc, "etime_sec", None)
            if not isinstance(proc, dict)
            else proc.get("uptime_sec")
        )
        publish_cmd = cmd
        if "--upload-only" in cmd:
            upload_only_proc = True
        proc_info = {
            "role": role,
            "pid": pid,
            "uptime": (
                _human_etime_seconds(int(up))
                if isinstance(up, (int, float)) and up >= 0
                else ""
            ),
            "tip": tip[:80],
        }

    log_detail = parse_upload_log_detail(temp_dir)
    diag_detail = _upload_diag_progress(temp_dir)
    log_fresh = False
    for src in (log_detail, diag_detail):
        if not src or not isinstance(src.get("log_ts"), datetime):
            continue
        age = (datetime.now() - src["log_ts"]).total_seconds()
        # 256 MB PUT @ ~2–3 MB/s can sit quiet >3 min between log lines.
        if 0 <= age <= 600.0:
            log_fresh = True
            break

    upload_alive = False
    if phase in ("upload", "oauth"):
        # Ghost upload@100% in status.json must not stay active after PUT ended.
        upload_alive = upload_put_still_active(
            temp_dir, st, processes=procs
        ) or (
            # Tests / minimal fixtures: fresh mid-upload without temp_dir helpers.
            temp_dir is None and phase in ("upload", "oauth")
        )
        if (
            upload_alive
            and temp_dir is not None
            and phase == "upload"
            and not upload_only_proc
            and not (
                isinstance(queue_snap, dict) and queue_snap.get("uploading")
            )
            and not log_fresh
            and _status_is_stale(st)
        ):
            upload_alive = False
    elif upload_only_proc and not ffmpeg_encode:
        # Prefetch import owns status.json (phase=import) while upload runs.
        upload_alive = True
    elif proc_info and log_fresh and not ffmpeg_encode:
        # publish alive after compose→upload; status.json may still say compose.
        upload_alive = True

    # When live status is import/compose, synthesize upload context from
    # publish CLI / log file name so we don't show import % as upload %.
    upload_st = dict(st)
    parsed_cli = _parse_publish_cli(publish_cmd) if publish_cmd else None
    if parsed_cli and (upload_alive or upload_only_proc):
        upload_st["record_type"] = parsed_cli[0]
        upload_st["chunk_index"] = parsed_cli[1]
        if int(upload_st.get("trip_index") or 0) <= 0:
            upload_st["trip_index"] = 1
    file_from_log = str(
        (log_detail or {}).get("file")
        or (diag_detail or {}).get("file")
        or ""
    ).strip()
    if file_from_log:
        upload_st["upload_file"] = file_from_log
        m_part = re.match(r"part_(\d+)\.mp4$", file_from_log, re.I)
        if m_part and int(upload_st.get("chunk_index") or 0) <= 0:
            upload_st["chunk_index"] = int(m_part.group(1))

    def _src_age(src: dict | None) -> float:
        if not src or not isinstance(src.get("log_ts"), datetime):
            return 1e18
        return (datetime.now() - src["log_ts"]).total_seconds()

    telem = None
    candidates = [s for s in (log_detail, diag_detail) if s]
    if candidates:
        telem = min(candidates, key=_src_age)
    use_log_telemetry = phase not in ("upload", "oauth") or not isinstance(
        st.get("percent"), (int, float)
    )
    if use_log_telemetry and telem:
        if isinstance(telem.get("percent"), (int, float)):
            upload_st["percent"] = float(telem["percent"])
        if isinstance(telem.get("speed"), (int, float)):
            upload_st["speed"] = float(telem["speed"])
            upload_st["speed_unit"] = "MB/s"
        if telem.get("bytes_txt"):
            upload_st["detail"] = str(telem["bytes_txt"])
        if telem.get("eta"):
            upload_st["eta"] = telem["eta"]
        if telem.get("elapsed"):
            upload_st["elapsed"] = telem["elapsed"]

    active = upload_alive
    # Idle map: pending part_NN.mp4 only — never the in-progress compose trip.
    idle_live = dict(upload_st)
    if not active:
        idle_live.pop("trip_index", None)
        # Drop compose chunk focus; prefer last upload part from log/diag.
        if file_from_log:
            idle_live["upload_file"] = file_from_log
            m_part = re.match(r"part_(\d+)\.mp4$", file_from_log, re.I)
            if m_part:
                idle_live["chunk_index"] = int(m_part.group(1))
        elif phase in ("compose", "stall", "import"):
            idle_live["chunk_index"] = 0
        if not str(idle_live.get("record_type") or "").strip():
            idle_live["record_type"] = str(st.get("record_type") or "Normal")
    flow = build_upload_panel_flow(
        phase=phase,
        upload_alive=upload_alive,
        upload_queue=upload_queue,
        uploading_job=uploading_job if isinstance(uploading_job, dict) else None,
        live=upload_st if active else idle_live,
    )
    filemap = _upload_panel_filemap(
        temp_dir=temp_dir,
        live=idle_live if not active else upload_st,
        rows=rows,
        types=types,
        uploading=upload_alive,
        upload_queue=upload_queue,
        uploading_job=uploading_job if isinstance(uploading_job, dict) else None,
    )
    idle_payload = {
        "active": False,
        "phase": "",
        "stalled": False,
        "title": "upload",
        "percent": None,
        "bytes_txt": "",
        "speed": "",
        "eta": "",
        "elapsed": "",
        "file": "",
        "output_path": "",
        "youtube_url": "",
        "detail": "",
        "short": "",
        "meta": {},
        "process": None,
        "log_lines": [],
        "rows": [],
        "filemap": filemap,
        "flow": flow,
    }
    if not active:
        # Soft hint when part sits on disk waiting for resume.
        pending_note = ""
        snap_wait = ""
        if isinstance(queue_snap, dict):
            snap_wait = str(queue_snap.get("wait_reason") or "").strip()
        if file_from_log or (diag_detail and diag_detail.get("percent") is not None):
            pct_hint = None
            if log_detail and isinstance(log_detail.get("percent"), (int, float)):
                pct_hint = float(log_detail["percent"])
            elif diag_detail and isinstance(diag_detail.get("percent"), (int, float)):
                pct_hint = float(diag_detail["percent"])
            name = file_from_log or (diag_detail or {}).get("file") or "part_??.mp4"
            if pct_hint is not None and pct_hint < 99.5:
                pending_note = (
                    f"ожидание upload — {name} прерван @ {pct_hint:.0f}% "
                    "(resume при следующем upload-only)"
                )
        if snap_wait:
            idle_payload["detail"] = snap_wait
            idle_payload["wait_reason"] = snap_wait
        elif pending_note:
            idle_payload["detail"] = pending_note
            idle_payload["wait_reason"] = pending_note
        elif upload_queue:
            names = ", ".join(str(q.get("part") or "") for q in upload_queue[:4])
            idle_payload["detail"] = (
                f"очередь upload ({len(upload_queue)}): {names}"
                + (" …" if len(upload_queue) > 4 else "")
                + " — фоновый worker зальёт ∥ prep"
            )
        idle_payload["upload_queue"] = upload_queue
        idle_payload["uploading_job"] = uploading_job
        return idle_payload

    trip_idx = upload_st.get("trip_index")
    trip_label = ""
    file_name = file_from_log
    if file_name.lower().startswith("part_"):
        trip_label = Path(file_name).stem  # part_01
    elif isinstance(trip_idx, int) and trip_idx > 0:
        trip_label = f"trip_{int(trip_idx):02d}"
    short, detail_line = format_upload_detail(
        upload_st, log_detail=log_detail or diag_detail, trip_label=trip_label
    )
    meta = parse_upload_meta_from_log(temp_dir)

    record_type = str(upload_st.get("record_type") or "").strip()
    chunk = upload_st.get("chunk_index")
    title_bits: list[str] = []
    if rows:
        for row in rows:
            rt = str(_row_field_safe(row, "record_type") or "")
            ci = _row_field_safe(row, "chunk_index")
            if rt == record_type and ci == chunk:
                disp = _row_field_safe(row, "chunk_display_index")
                total = _row_field_safe(row, "chunk_total")
                if isinstance(disp, int) and isinstance(total, int) and disp and total:
                    title_bits.append(f"р{disp}/{total}")
                break
    if record_type:
        title_bits.append(record_type)
    if trip_label:
        title_bits.append(trip_label)
    title = " · ".join(title_bits) if title_bits else "upload"

    pct = None
    if isinstance(upload_st.get("percent"), (int, float)):
        pct = float(upload_st["percent"])
    elif log_detail and isinstance(log_detail.get("percent"), (int, float)):
        pct = float(log_detail["percent"])
    elif diag_detail and isinstance(diag_detail.get("percent"), (int, float)):
        pct = float(diag_detail["percent"])

    speed = (
        upload_st.get("speed")
        if isinstance(upload_st.get("speed"), (int, float))
        else None
    )
    if speed is None and log_detail:
        speed = log_detail.get("speed")
    if speed is None and diag_detail:
        speed = diag_detail.get("speed")
    unit = str(
        upload_st.get("speed_unit")
        or (log_detail or {}).get("speed_unit")
        or "MB/s"
    )
    speed_txt = ""
    if isinstance(speed, (int, float)) and speed > 0:
        speed_txt = f"{float(speed):.1f} {unit}"

    eta = str(
        upload_st.get("eta") or (log_detail or {}).get("eta") or ""
    ).strip()
    elapsed = str(
        upload_st.get("elapsed") or (log_detail or {}).get("elapsed") or ""
    ).strip()
    bytes_txt = str(
        (log_detail or {}).get("bytes_txt")
        or (diag_detail or {}).get("bytes_txt")
        or ""
    ).strip()
    if not bytes_txt:
        detail_raw = str(upload_st.get("detail") or "").strip()
        if detail_raw:
            bytes_txt = detail_raw.split("·")[0].strip()
    if not file_name:
        file_name = str(meta.get("file") or "").strip()
    if not file_name and trip_label:
        file_name = f"{trip_label}.mp4"
    stalled = bool(st.get("stalled")) or phase == "stall"

    out_path = ""
    path = _resolve_upload_mp4(
        temp_dir,
        record_type,
        int(chunk) if isinstance(chunk, int) else 0,
        int(trip_idx) if isinstance(trip_idx, int) else 0,
    )
    if path is not None:
        out_path = str(path)
        try:
            if path.is_file() and not meta.get("file_size"):
                meta["file_size"] = _compose_output_size_txt(path.stat().st_size)
        except OSError:
            pass

    youtube_url = str(
        st.get("youtube_url") or meta.get("youtube_url") or ""
    ).strip()
    if not youtube_url and rows:
        for row in rows:
            rt = str(_row_field_safe(row, "record_type") or "")
            ci = _row_field_safe(row, "chunk_index")
            ti = _row_field_safe(row, "trip_index")
            if (
                rt == record_type
                and ci == chunk
                and (not trip_idx or ti == trip_idx)
            ):
                url = _row_field_safe(row, "youtube_url")
                if url:
                    youtube_url = str(url)
                    break

    log_lines: list[str] = []
    if temp_dir is not None:
        for line in collect_live_log_lines(temp_dir, limit=6):
            low = line.lower()
            if any(
                tok in low
                for tok in (
                    "upload",
                    "uploaded",
                    "youtube",
                    "quota",
                    "oauth",
                    "resume",
                    "youtu.be",
                )
            ):
                log_lines.append(line)
        if not log_lines:
            log_lines = collect_live_log_lines(temp_dir, limit=3)

    rows_kv: list[dict[str, str]] = []
    if isinstance(pct, (int, float)):
        rows_kv.append({"k": "Прогресс", "v": f"{pct:.0f}%"})
    if bytes_txt:
        rows_kv.append({"k": "Байты", "v": bytes_txt})
    if speed_txt:
        rows_kv.append({"k": "Скорость", "v": speed_txt})
    if elapsed:
        rows_kv.append({"k": "Прошло", "v": elapsed})
    if eta:
        rows_kv.append({"k": "ETA", "v": eta})
    if file_name:
        rows_kv.append({"k": "Файл", "v": file_name})
    if meta.get("file_size"):
        rows_kv.append({"k": "Размер", "v": meta["file_size"]})
    if meta.get("title"):
        rows_kv.append({"k": "Title", "v": meta["title"]})
    if meta.get("privacy"):
        rows_kv.append({"k": "Privacy", "v": meta["privacy"]})
    if meta.get("clips"):
        rows_kv.append({"k": "Клипы", "v": meta["clips"]})
    if meta.get("chunk"):
        rows_kv.append({"k": "Chunk PUT", "v": meta["chunk"]})
    if meta.get("resume"):
        rows_kv.append({"k": "Resume", "v": meta["resume"]})
    if meta.get("quota"):
        rows_kv.append({"k": "Quota", "v": meta["quota"]})
    if meta.get("avg_speed"):
        rows_kv.append({"k": "Avg", "v": meta["avg_speed"]})
    if youtube_url:
        rows_kv.append({"k": "YouTube", "v": youtube_url})
    if proc_info and proc_info.get("pid"):
        up = proc_info.get("uptime") or ""
        rows_kv.append(
            {
                "k": "Процесс",
                "v": f"{proc_info['role']} pid {proc_info['pid']}"
                + (f" · {up}" if up else ""),
            }
        )
    if out_path:
        rows_kv.append({"k": "Путь", "v": out_path})
    if detail_line and not any(r["v"] == detail_line for r in rows_kv):
        rows_kv.insert(0, {"k": "Сводка", "v": detail_line})
    waiting = [
        q
        for q in upload_queue
        if not (
            isinstance(queue_snap, dict)
            and queue_snap.get("uploading")
            and q.get("record_type") == queue_snap["uploading"].get("record_type")
            and q.get("chunk_index") == queue_snap["uploading"].get("chunk_index")
        )
    ]
    if waiting:
        rows_kv.append(
            {
                "k": "Очередь",
                "v": ", ".join(
                    f"{q.get('part')} ({q.get('size', '')})" for q in waiting[:5]
                )
                + (" …" if len(waiting) > 5 else ""),
            }
        )

    wait_reason = _resolve_upload_wait_reason(
        live=st,
        upload_st=upload_st,
        queue_snap=queue_snap if isinstance(queue_snap, dict) else None,
        pct=pct,
        youtube_url=youtube_url,
        speed_txt=speed_txt,
        temp_dir=temp_dir,
        log_lines=log_lines,
    )
    if wait_reason:
        rows_kv.insert(0, {"k": "Сейчас", "v": wait_reason})
        # Keep head detail from looking like a frozen 100%/ETA 0s bar.
        if not detail_line or (
            isinstance(pct, (int, float)) and float(pct) >= 99.5
        ):
            detail_line = wait_reason

    return {
        "active": True,
        "phase": "oauth" if phase == "oauth" else "upload",
        "stalled": stalled,
        "title": title,
        "percent": pct,
        "bytes_txt": bytes_txt,
        "speed": speed_txt,
        "eta": eta,
        "elapsed": elapsed,
        "file": file_name,
        "output_path": out_path,
        "youtube_url": youtube_url,
        "detail": detail_line or short or "",
        "short": short,
        "wait_reason": wait_reason,
        "meta": meta,
        "process": proc_info,
        "log_lines": log_lines,
        "rows": rows_kv,
        "filemap": filemap,
        "flow": flow,
        "upload_queue": upload_queue,
        "uploading_job": uploading_job,
    }


def _row_field_safe(row: object, key: str, default: object = None) -> object:
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


def format_upload_detail(
    st: dict | None,
    *,
    log_detail: dict | None = None,
    trip_label: str = "",
    percent_override: float | None = None,
) -> tuple[str, str | None]:
    """Return (short lane text, optional second detail line) for upload."""
    st = st if isinstance(st, dict) else {}
    log_detail = log_detail or {}
    pct = percent_override
    if not isinstance(pct, (int, float)):
        pct = st.get("percent")
    if not isinstance(pct, (int, float)):
        pct = log_detail.get("percent")
    speed = st.get("speed")
    if not isinstance(speed, (int, float)):
        speed = log_detail.get("speed")
    unit = str(st.get("speed_unit") or log_detail.get("speed_unit") or "MB/s")
    eta = str(st.get("eta") or log_detail.get("eta") or "").strip()
    elapsed = str(st.get("elapsed") or log_detail.get("elapsed") or "").strip()
    bytes_txt = str(log_detail.get("bytes_txt") or "").strip()
    detail_raw = str(st.get("detail") or "").strip()
    if not bytes_txt and detail_raw:
        # "100.0 MB/1.2 GB · 2.5 MB/s" → keep size portion
        bytes_txt = detail_raw.split("·")[0].strip()
    record_type = str(st.get("record_type") or "").strip()
    file_name = str(log_detail.get("file") or "").strip()

    short_bits: list[str] = []
    if isinstance(pct, (int, float)):
        short_bits.append(f"{float(pct):.0f}%")
    if trip_label:
        short_bits.append(trip_label)
    short = " ".join(short_bits)

    parts: list[str] = []
    if record_type:
        parts.append(record_type)
    if file_name:
        parts.append(file_name[:28])
    if bytes_txt:
        parts.append(bytes_txt)
    elif isinstance(pct, (int, float)):
        parts.append(f"{float(pct):.0f}%")
    if isinstance(speed, (int, float)) and speed > 0:
        parts.append(f"{float(speed):.1f} {unit}")
    if elapsed:
        parts.append(elapsed)
    if eta:
        parts.append(f"ETA {eta}")
    detail_line = " · ".join(parts) if parts else None
    return short, detail_line


def _cameras_seen_in_log(temp_dir: Path | None) -> list[str]:
    """Unique Type/Cam in order of first seen; last entry = most recent activity."""
    if temp_dir is None:
        return []
    text = _tail_text(temp_dir / "publish_all.log", max_bytes=120_000)
    if not text:
        return []
    first: list[str] = []
    latest = ""
    for line in text.splitlines():
        cam = ""
        m = _MERGE_CAMERA_LINE_RE.search(line)
        if m:
            cam = m.group(1).strip()
        else:
            m2 = _MERGE_CAMERA_RE.search(line)
            if m2:
                cam = m2.group(1).strip()
        if not cam:
            # Also track from copy Front/Back tokens / filename suffix
            if "[copy]" in line and "ok in" not in line:
                m3 = _COPY_LOG_RE.search(line)
                if m3 and m3.group(1):
                    # Need record type from context — skip bare Front here
                    pass
            continue
        latest = cam
        if cam not in first:
            first.append(cam)
    if latest and (not first or first[-1] != latest):
        # Move latest to end so [-1] is the active camera session
        first = [c for c in first if c != latest] + [latest]
    return first


def _merge_output_exists(video_dir: Path | None, name: str) -> bool:
    if not video_dir or not name:
        return False
    base = Path(name).name
    for rt in ("Parking", "Event", "Normal"):
        for cam in ("Front", "Back"):
            path = video_dir / rt / cam / base
            try:
                if path.is_file() and path.stat().st_size > 1_000_000:
                    return True
            except OSError:
                continue
    return False


def _sibling_merge_name(output: str, camera: str) -> str:
    """PA_…_F.mp4 ↔ PA_…_B.mp4 for the requested camera."""
    out = output
    upper = out.upper()
    if upper.endswith("_F.MP4"):
        return out[:-6] + ("_F.mp4" if camera == "Front" else "_B.mp4")
    if upper.endswith("_B.MP4"):
        return out[:-6] + ("_B.mp4" if camera == "Back" else "_F.mp4")
    return out


_COVERAGE_CACHE: dict[str, tuple[float, dict]] = {}
_COVERAGE_TTL_SEC = 8.0
_MIN_COVERAGE = 0.98


def _ffprobe_duration_sec(path: Path) -> float | None:
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=nk=1:nw=1",
                str(path),
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=8,
        ).strip()
        return float(out) if out else None
    except (OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def _trip_need_from_plan(
    temp_dir: Path | None, record_type: str
) -> tuple[float | None, object | None]:
    """Return (duration_sec, trip_start) for the single-video type trip."""
    if temp_dir is None:
        return None, None
    try:
        from plan_estimate import load_autopilot_plan

        chunks = load_autopilot_plan(temp_dir) or []
    except Exception:
        return None, None
    for chunk in chunks:
        if getattr(chunk, "record_type", "") != record_type:
            continue
        trips = getattr(chunk, "trips", None) or []
        if not trips:
            continue
        trip = trips[0]
        dur = float(getattr(trip, "duration_sec", 0) or 0)
        start = getattr(trip, "start", None)
        if dur > 0:
            return dur, start
    return None, None


def _camera_coverage(
    *,
    video_dir: Path | None,
    temp_dir: Path | None,
    record_type: str,
    camera: str,
    need_sec: float,
    trip_start,
    output_name: str = "",
    merge_d: dict | None = None,
    copy_d: dict | None = None,
) -> dict:
    """Live coverage for one camera vs trip need (≥98%)."""
    label = f"{record_type}/{camera}"
    result = {
        "label": label,
        "pct": 0.0,
        "have_sec": 0.0,
        "need_sec": need_sec,
        "source": "нет файла",
        "ok": False,
    }
    if need_sec <= 0 or video_dir is None:
        return result

    cache_key = f"{video_dir}:{label}:{output_name}"
    now = time.monotonic()
    cached = _COVERAGE_CACHE.get(cache_key)
    if cached and now - cached[0] < _COVERAGE_TTL_SEC:
        return dict(cached[1])

    have = 0.0
    source = "нет файла"

    # 1) Finished merge on SSD — plan_segments coverage (accurate)
    try:
        from compose_70mai import plan_segments, scan_merged_clips

        clips = scan_merged_clips(
            video_dir, camera, record_type=record_type, probe=True
        )
        if clips and trip_start is not None:
            try:
                segs = plan_segments(clips, trip_start, need_sec, 0.0)
                have = sum(seg.duration for seg in segs)
                source = "merge SSD"
            except (ValueError, OSError, RuntimeError):
                # Clip exists but does not cover this trip window
                have = 0.0
                source = "merge SSD (не покрывает поездку)"
        elif clips:
            dur = getattr(clips[0], "duration", None)
            if isinstance(dur, (int, float)) and dur > 0:
                have = float(dur)
                source = "merge SSD (длительность)"
    except Exception:
        pass

    # Active camera only: in-progress part/partial (ignore stale sibling leftovers)
    active_cam = ""
    if merge_d and merge_d.get("camera"):
        active_cam = str(merge_d["camera"]).rsplit("/", 1)[-1]
    elif copy_d and copy_d.get("camera"):
        active_cam = str(copy_d["camera"]).rsplit("/", 1)[-1]
    is_active = bool(active_cam) and active_cam == camera

    if have <= 0 and is_active and output_name:
        sibling = _sibling_merge_name(output_name, camera)
        batch = None
        if merge_d and merge_d.get("batch_cur") is not None:
            batch = int(merge_d["batch_cur"])
        partial = _find_merge_partial(video_dir, sibling, batch)
        if partial is None:
            partial = _find_merge_partial(video_dir, output_name, batch)
        if partial is not None:
            dur = _ffprobe_duration_sec(partial)
            if dur and dur > 0:
                have = dur
                source = f"partial {partial.name}"

    # Rough estimate from batch/copy while this camera is building
    if have <= 0 and is_active and merge_d:
        bc = merge_d.get("batch_cur")
        bt = merge_d.get("batch_total")
        if isinstance(bc, int) and isinstance(bt, int) and bt > 0:
            have = need_sec * (bc / bt)
            source = f"оценка merge {bc}/{bt}"
        elif copy_d and copy_d.get("cur") is not None and copy_d.get("total"):
            cur, total = int(copy_d["cur"]), int(copy_d["total"])
            if total > 0:
                have = need_sec * (cur / total)
                source = f"оценка copy {cur}/{total}"

    pct = min(100.0, 100.0 * have / need_sec) if need_sec > 0 else 0.0
    result = {
        "label": label,
        "pct": pct,
        "have_sec": have,
        "need_sec": need_sec,
        "source": source,
        "ok": have >= need_sec * _MIN_COVERAGE,
    }
    _COVERAGE_CACHE[cache_key] = (now, result)
    return result


def _format_coverage_line(cov: dict) -> str:
    pct = float(cov.get("pct") or 0)
    need = float(cov.get("need_sec") or 0)
    have = float(cov.get("have_sec") or 0)
    mark = "✓" if cov.get("ok") else "✗"
    need_m = need / 60.0
    have_m = have / 60.0
    src = str(cov.get("source") or "")
    return (
        f"{mark} {cov.get('label')}: {pct:.0f}% "
        f"({have_m:.0f}/{need_m:.0f}м) [{src}]"
    )



def format_compose_wait(
    *,
    temp_dir: Path | None,
    video_dir: Path | None = None,
    import_alive: bool = False,
    compose_on: bool = False,
    compose_done: bool = False,
    upload_on: bool = False,
    st: dict | None = None,
) -> tuple[str, list[str]]:
    """Explain why compose waits and how much import remains."""
    if compose_on or compose_done or upload_on:
        return "", []

    copy_d = parse_copy_log_detail(temp_dir) if import_alive or temp_dir else None
    merge_d = parse_merge_log_detail(temp_dir) if temp_dir else None
    cameras = _cameras_seen_in_log(temp_dir)

    record = str((st or {}).get("record_type") or "").strip()
    if not record and cameras:
        record = cameras[-1].split("/", 1)[0]
    if not record and copy_d and "/" in str(copy_d.get("camera") or ""):
        record = str(copy_d["camera"]).split("/", 1)[0]
    if not record:
        record = "Parking"

    need_sec, trip_start = _trip_need_from_plan(temp_dir, record)
    if need_sec is None and merge_d and merge_d.get("session_min"):
        try:
            need_sec = float(merge_d["session_min"]) * 60.0
        except (TypeError, ValueError):
            need_sec = None
    if need_sec is None:
        need_sec = 0.0

    out_name = str((merge_d or {}).get("output") or "")
    coverages = [
        _camera_coverage(
            video_dir=video_dir,
            temp_dir=temp_dir,
            record_type=record,
            camera=cam,
            need_sec=float(need_sec),
            trip_start=trip_start,
            output_name=out_name,
            merge_d=merge_d,
            copy_d=copy_d,
        )
        for cam in ("Front", "Back")
    ]

    need = [f"{record}/Front", f"{record}/Back"]
    ready = [c["label"] for c in coverages if c.get("ok")]

    current = ""
    if copy_d and copy_d.get("camera"):
        current = str(copy_d["camera"])
    elif merge_d and merge_d.get("camera"):
        current = str(merge_d["camera"])
    elif cameras:
        current = cameras[-1]
    if current and "/" not in current:
        current = f"{record}/{current}"

    if current in ready:
        ready = [r for r in ready if r != current]

    now_bits: list[str] = []
    eta_left: list[str] = []
    if copy_d and copy_d.get("cur") is not None and copy_d.get("total"):
        cur, total = int(copy_d["cur"]), int(copy_d["total"])
        now_bits.append(f"copy {cur}/{total}")
        if copy_d.get("eta"):
            eta_left.append(f"copy {copy_d['eta']}")
        elif copy_d.get("avg_sec"):
            left = max(0, total - cur + (1 if copy_d.get("in_progress") else 0))
            if left:
                eta_left.append(
                    f"copy {_human_etime_seconds(int(float(copy_d['avg_sec']) * left))}"
                )
    if merge_d and merge_d.get("batch_cur") is not None and merge_d.get("batch_total"):
        bc, bt = int(merge_d["batch_cur"]), int(merge_d["batch_total"])
        now_bits.append(f"merge batch {bc}/{bt}")
        left_b = max(0, bt - bc)
        batch_sec = 90.0
        es = _parse_duration_token(str(merge_d.get("elapsed") or ""))
        if es and es >= 10:
            batch_sec = float(es)
        if left_b:
            eta_left.append(
                f"merge {_human_etime_seconds(int(batch_sec * left_b))}"
            )

    remain_cams = [c for c in need if c not in ready]
    latest_cam = current or (cameras[-1] if cameras else "")
    back_not_started = (
        f"{record}/Back" in remain_cams
        and bool(latest_cam)
        and str(latest_cam).endswith("/Front")
    )

    extra = f"{record} Front+Back"
    both_ok = all(c.get("ok") for c in coverages)
    if both_ok:
        extra = f"{record} Front+Back ✓ готово к compose"

    lines = [
        f"условие: merge {record}/Front и {record}/Back на SSD "
        f"(покрытие ≥{_MIN_COVERAGE * 100:.0f}% поездки"
        + (f", нужно {_human_etime_seconds(int(need_sec))}" if need_sec else "")
        + ")",
        "покрытие: " + " · ".join(_format_coverage_line(c) for c in coverages),
    ]
    if ready:
        lines.append(f"уже готово: {', '.join(ready)}")
    if current or now_bits:
        lines.append(
            "сейчас: "
            + " · ".join(x for x in [current or None, " · ".join(now_bits) or None] if x)
        )
    left = []
    if remain_cams:
        left.append(" → ".join(remain_cams))
    if eta_left:
        left.append("текущая камера ≈ " + " + ".join(eta_left))
    if back_not_started:
        left.append("потом весь Back (~столько же)")
    if left:
        lines.append("осталось: " + " · ".join(left))
    elif not import_alive:
        lines.append("осталось: очередь до import/compose этой поездки")
    return extra, lines


def diagnose_pipeline_bottleneck(
    *,
    temp_dir: Path | None,
    copy_on: bool,
    merge_on: bool,
    compose_on: bool,
    upload_on: bool,
    copy_done: bool,
    merge_done: bool,
    compose_done: bool,
    video_done: bool,
    import_alive: bool,
    stale: bool,
    log_fallback: dict[str, str] | None,
    merge_detail_line: str | None,
    st: dict | None,
    procs: list,
    compose_detail_line: str | None = None,
    upload_detail_line: str | None = None,
) -> str | None:
    """One-line bottleneck / who-is-waiting diagnosis."""
    if stale and not import_alive and not any(
        (copy_on, merge_on, compose_on, upload_on)
    ):
        if video_done or str((st or {}).get("phase") or "") == "done":
            return None
        return "нет свежего статуса — смотри proc и publish_all.log"

    if video_done and not any((copy_on, merge_on, compose_on, upload_on)):
        return None

    def _waiting() -> list[str]:
        out: list[str] = []
        if not copy_on and not copy_done:
            out.append("copy")
        if not merge_on and not merge_done:
            out.append("merge")
        if not compose_on and not compose_done:
            out.append("compose")
        if not upload_on and not video_done:
            out.append("upload")
        return out

    waiting = _waiting()
    copy_frac = (
        _parse_copy_fraction(log_fallback["copy"])
        if log_fallback and log_fallback.get("copy")
        else None
    )
    copy_mbps = _copy_speed_from_log(temp_dir)
    merge_mbps = None
    if merge_detail_line:
        m = re.search(r"([\d.]+)\s*MB/s", merge_detail_line)
        if m:
            merge_mbps = float(m.group(1))

    bottleneck = ""
    note = ""
    if import_alive:
        if copy_on and merge_on:
            if copy_mbps and merge_mbps and copy_mbps < merge_mbps * 0.6:
                bottleneck = f"copy SD→SSD (~{copy_mbps:.0f} MB/s)"
                note = f"merge ~{merge_mbps:.0f} MB/s, ждёт данные с SD"
            else:
                bottleneck = "copy+merge параллельно"
        elif merge_on and not copy_on:
            bottleneck = "merge concat"
            if copy_frac and copy_frac[0] < copy_frac[1]:
                note = f"ждёт copy ({copy_frac[0]}/{copy_frac[1]})"
        elif copy_on and not merge_on:
            bottleneck = f"copy SD→SSD (~{copy_mbps:.0f} MB/s)" if copy_mbps else "copy SD→SSD"
            if copy_frac:
                note = f"{copy_frac[0]}/{copy_frac[1]} — merge ждёт буфер"
    elif compose_on:
        bottleneck = "compose F+B"
        if compose_detail_line:
            m = re.search(r"([\d.]+)x", compose_detail_line)
            if m:
                note = f"encode ~{m.group(1)}x realtime"
            else:
                note = compose_detail_line[:48]
    elif upload_on:
        bottleneck = "upload YouTube"
        if upload_detail_line:
            m = re.search(r"([\d.]+)\s*MB/s", upload_detail_line)
            if m:
                note = f"~{m.group(1)} MB/s"
            else:
                note = upload_detail_line[:48]
    elif import_alive:
        bottleneck = "import"

    parts = [f"ожидание: {', '.join(waiting) if waiting else '—'}"]
    if bottleneck:
        parts.append(f"узкое место: {bottleneck}")
    if note:
        parts.append(note)
    return "  |  ".join(parts)


def _import_progress_from_log(
    temp_dir: Path | None,
    *,
    video_dir: Path | None = None,
) -> dict[str, str] | None:
    """When status.json is stale but import is alive, scrape publish_all.log."""
    if temp_dir is None:
        return None
    log_path = temp_dir / "publish_all.log"
    if not log_path.is_file():
        return None
    try:
        with log_path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 96_000))
            chunk = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    copy_txt = ""
    merge_txt = ""
    for line in chunk.splitlines():
        if "[copy]" in line:
            m = _COPY_LOG_RE.search(line)
            if m and "ok in" not in line:
                bits = [
                    x
                    for x in (
                        m.group(1),
                        m.group(2),
                        (m.group(3) or "")[:36] or None,
                        m.group(4),
                    )
                    if x
                ]
                if bits:
                    copy_txt = " ".join(bits)
            elif "ok in" not in line:
                idx = line.find("[copy]")
                copy_txt = line[idx + 7 :].strip()[:56]
        if "[merge]" in line:
            m = _MERGE_LOG_RE.search(line)
            merge_txt = (m.group(1).strip() if m else line.strip())[:48]
    merge_detail = parse_merge_log_detail(temp_dir)
    merge_short, merge_extra = format_merge_detail(merge_detail, video_dir=video_dir)
    if merge_short:
        merge_txt = merge_short
    copy_detail = parse_copy_log_detail(temp_dir)
    copy_short, copy_extra = format_copy_detail(copy_detail)
    if copy_short:
        # Main lane: Front 17/248 name 126 MB
        if copy_detail and copy_detail.get("cur") is not None and copy_detail.get("total"):
            cam = ""
            raw_cam = str(copy_detail.get("camera") or "")
            if raw_cam.endswith("/Front") or raw_cam == "Front":
                cam = "Front "
            elif raw_cam.endswith("/Back") or raw_cam == "Back":
                cam = "Back "
            elif raw_cam:
                cam = f"{raw_cam} "
            # copy_short already has camera prefix — avoid doubling
            name = str(copy_detail.get("file") or copy_short)
            copy_txt = f"{cam}{copy_detail['cur']}/{copy_detail['total']} {name[:32]}"
            if copy_detail.get("size_mb"):
                copy_txt += f" {int(copy_detail['size_mb'])} MB"
        else:
            copy_txt = copy_short
    if not copy_txt and not merge_txt and not merge_extra and not copy_extra:
        return None
    out: dict[str, str] = {}
    if copy_txt:
        out["copy"] = copy_txt
    if copy_extra:
        out["copy_detail"] = copy_extra
    if merge_txt:
        out["merge"] = merge_txt
    if merge_extra:
        out["merge_detail"] = merge_extra
    return out or None


def _backfill_status_from_import_log(temp_dir: Path) -> bool:
    """If import is live but status.json is stale/missing --status-dir, write from log.

    Keeps autopilot_status.json fresh for this run without restarting import.
    Uses read_status (not resolve_live_status) to avoid recursion when called
    from clear_stale_upload_status / resolve_live_status.
    """
    procs = list_pipeline_processes()
    if not any(p.role == "import" for p in procs):
        return False
    if resolve_prefetch_import(temp_dir, procs):
        return False
    st = read_status(temp_dir)
    if st and str(st.get("phase") or "") == "import" and not _status_is_stale(st):
        return False
    snap = _import_progress_from_log(temp_dir, video_dir=temp_dir.parent)
    if not snap:
        return False
    copy_txt = snap.get("copy") or ""
    merge_txt = snap.get("merge") or ""
    merge_detail = snap.get("merge_detail") or ""
    detail = " · ".join(x for x in (copy_txt, merge_txt, merge_detail) if x)
    percent: float | None = None
    m = re.search(r"(\d+)/(\d+)", copy_txt)
    if m and int(m.group(2)) > 0:
        percent = 100.0 * int(m.group(1)) / int(m.group(2))
    # Prefer type from log filename (NO_/EV_/PA_); fall back to prior status.
    record_type = "Normal"
    log_st = read_import_progress_from_log(temp_dir)
    if log_st and log_st.get("record_type"):
        record_type = str(log_st["record_type"])
    elif st and st.get("record_type"):
        record_type = str(st["record_type"])
    conveyors = {
        "copy": {
            "active": bool(copy_txt),
            "file": copy_txt.split(" ", 1)[-1] if copy_txt else "",
            "chunk": "",
            "clip": copy_txt,
            "detail": copy_txt,
        },
        "merge": {
            "active": bool(merge_txt),
            "file": merge_txt,
            "chunk": "",
            "clip": merge_detail or merge_txt,
            "detail": merge_detail or merge_txt,
            "elapsed": "",
        },
    }
    try:
        write_import_status(
            temp_dir,
            record_type=record_type,
            percent=percent,
            detail=detail[:80],
            conveyors=conveyors,
            stage_ahead="copy" if copy_txt else "merge",
        )
    except OSError:
        return False
    return True


def collect_stage_outcomes(
    *,
    temp_dir: Path | None,
    video_dir: Path | None,
    st: dict | None,
    rows: list,
    copy_done: bool,
    merge_done: bool,
    compose_done: bool,
    upload_done: bool,
) -> dict[str, str]:
    """Human results for finished pipeline stages (so ✓ is not an empty hang)."""
    out: dict[str, str] = {}
    record_type = str((st or {}).get("record_type") or "")
    chunk_index = int((st or {}).get("chunk_index") or 0)
    if not record_type:
        for row in rows:
            if getattr(row, "status", "") in (
                "compose",
                "upload",
                "import",
                "done",
                "stall",
            ):
                record_type = row.record_type
                chunk_index = int(row.chunk_index or 0)
                break
    if not record_type and rows:
        record_type = rows[0].record_type
        chunk_index = int(rows[0].chunk_index or 1)

    text = ""
    if temp_dir is not None:
        text = _tail_text(temp_dir / "publish_all.log", max_bytes=160_000)

    if copy_done:
        bits: list[str] = []
        last_front = last_back = ""
        last_copy_ok = ""
        for line in text.splitlines():
            m = re.search(
                r"---\s+(Normal|Event|Parking)/(Front|Back)\s+done:\s+"
                r"(\d+)\s+merged",
                line,
            )
            if m and (not record_type or m.group(1) == record_type):
                if m.group(2) == "Front":
                    last_front = f"Front {m.group(3)} merge"
                else:
                    last_back = f"Back {m.group(3)} merge"
            m2 = re.search(
                r"\[copy\]\s+(?:(Front|Back)\s+)?(\d+)/(\d+):\s+ok",
                line,
            )
            if m2 and int(m2.group(2)) >= int(m2.group(3)):
                cam = m2.group(1) or ""
                last_copy_ok = f"{cam} {m2.group(2)}/{m2.group(3)} ok".strip()
        if last_front or last_back:
            bits = [x for x in (last_front, last_back) if x]
        elif last_copy_ok:
            bits = [last_copy_ok]
        out["copy"] = " · ".join(bits) if bits else "клипы на SSD"

    if merge_done:
        bits = []
        last_done = ""
        for line in text.splitlines():
            m = _MERGE_DONE_RE.search(line)
            if m:
                last_done = f"{m.group(1)} {m.group(2)} MB · {m.group(3)}"
            m2 = re.search(
                r"---\s+(Normal|Event|Parking)/(Front|Back)\s+done:\s+"
                r"(\d+)\s+merged",
                line,
            )
            if m2 and (not record_type or m2.group(1) == record_type):
                bits.append(f"{m2.group(2)} {m2.group(3)} файл(ов)")
        if last_done:
            bits = [last_done]
        elif bits:
            # de-dupe while keeping order
            seen: set[str] = set()
            uniq: list[str] = []
            for b in bits:
                if b in seen:
                    continue
                seen.add(b)
                uniq.append(b)
            bits = uniq
        # On-disk merges (may already be pruned after compose)
        if video_dir and record_type and not bits:
            sizes: list[str] = []
            for cam in ("Front", "Back"):
                folder = video_dir / record_type / cam
                if not folder.is_dir():
                    continue
                try:
                    mp4s = sorted(folder.glob("*.mp4"))
                except OSError:
                    mp4s = []
                if not mp4s:
                    continue
                path = mp4s[-1]
                try:
                    sz = path.stat().st_size
                except OSError:
                    continue
                sizes.append(f"{cam} {_fmt_gb(sz)} {path.name[:28]}")
            if sizes:
                bits = sizes
        out["merge"] = " · ".join(bits[:2]) if bits else "merges готовы (или pruned)"

    if compose_done and temp_dir is not None and record_type and chunk_index > 0:
        from publish_paths import compose_part_path, resolve_compose_trip_path

        candidates = [
            compose_part_path(temp_dir, record_type, chunk_index),
            resolve_compose_trip_path(temp_dir, record_type, chunk_index, 1),
        ]
        best: Path | None = None
        best_sz = 0
        for cand in candidates:
            try:
                if cand.is_file():
                    sz = cand.stat().st_size
                    if sz > best_sz:
                        best, best_sz = cand, sz
            except OSError:
                continue
        if best is not None and best_sz > 0:
            dur_txt = ""
            # Prefer planned duration from status/rows over ffprobe (cheap).
            for row in rows:
                if (
                    row.record_type == record_type
                    and int(row.chunk_index or 0) == chunk_index
                    and row.duration_sec > 0
                ):
                    from import_70mai import format_duration

                    dur_txt = format_duration(float(row.duration_sec))
                    break
            bits = [best.name, _fmt_gb(best_sz)]
            if dur_txt:
                bits.append(dur_txt)
            out["compose"] = " · ".join(bits)
        else:
            out["compose"] = "encode готов (файл уже в upload/pruned)"

    if upload_done:
        url = ""
        if isinstance(st, dict) and st.get("youtube_url"):
            url = str(st.get("youtube_url") or "")
        if not url:
            for row in rows:
                if (
                    row.record_type == record_type
                    and int(row.chunk_index or 0) == chunk_index
                    and row.youtube_url
                ):
                    url = row.youtube_url
                    break
        if url:
            out["upload"] = _youtube_display(url)
        else:
            # Last successful upload line in log
            for line in reversed(text.splitlines()):
                m = re.search(r"(?:Uploaded|video_id[=:]\s*|youtu\.be/)([A-Za-z0-9_-]{11})", line)
                if m:
                    out["upload"] = f"youtu.be/{m.group(1)}"
                    break
            if "upload" not in out:
                out["upload"] = "на YouTube"

    return out


def _format_pipeline_block(
    st: dict | None,
    rows: list,
    *,
    temp_dir: Path | None = None,
    video_dir: Path | None = None,
    stale: bool = False,
    log_fallback: dict[str, str] | None = None,
    import_alive: bool = False,
    procs: list | None = None,
    prefetch: PrefetchImportState | None = None,
    compact: bool = False,
) -> list[str]:
    """One line per pipeline step: copy / merge / compose / upload + status."""
    idle_complete = is_idle_complete(
        temp_dir=temp_dir, rows=rows, st=st, procs=procs
    )
    phase = str((st or {}).get("phase") or "").strip()
    conveyors = (st or {}).get("conveyors") if isinstance(st, dict) else None
    if not isinstance(conveyors, dict):
        conveyors = {}
    copy = conveyors.get("copy") if isinstance(conveyors.get("copy"), dict) else {}
    merge = conveyors.get("merge") if isinstance(conveyors.get("merge"), dict) else {}
    detail = str((st or {}).get("detail") or "").strip()
    pct = (st or {}).get("percent") if isinstance(st, dict) else None
    pct_s = f"{float(pct):.0f}%" if isinstance(pct, (int, float)) else ""

    active_row = next(
        (
            r
            for r in rows
            if getattr(r, "status", "")
            in ("compose", "upload", "import", "stall", "oauth")
        ),
        None,
    )
    if stale:
        # Old status.json — do not show ghost "► compose".
        active_row = None
        if phase == "done":
            pass
        elif rows:
            chunks_done, chunk_total, _ = chunk_summary_counts(rows)
            phase = "done" if chunk_total > 0 and chunks_done >= chunk_total else ""
        else:
            phase = ""

    if stale and idle_complete:
        stale = False

    copy_on = bool(copy.get("active")) and not stale and not idle_complete
    merge_on = bool(merge.get("active")) and not stale and not idle_complete
    compose_on = (not stale) and (not idle_complete) and (
        phase == "compose"
        or (active_row is not None and active_row.status == "compose")
    )
    upload_on = (not stale) and (not idle_complete) and (
        phase == "upload"
        or (active_row is not None and active_row.status == "upload")
    )
    import_on = (not stale) and (not idle_complete) and (
        phase == "import" or copy_on or merge_on
    )
    done_on = phase == "done" or (
        active_row is not None and active_row.status == "done"
    )

    copy_done = (not import_on and phase in ("compose", "upload", "done")) or (
        bool(copy) and not copy_on and merge_on
    )
    merge_done = phase in ("compose", "upload", "done")
    compose_done = phase in ("upload", "done") or (
        active_row is not None and active_row.status == "upload"
    )
    video_done = done_on

    if idle_complete:
        phase = "done"
        active_row = None
        copy_on = merge_on = compose_on = upload_on = import_on = False
        copy_done = merge_done = compose_done = video_done = True

    def _short_lane(info: dict) -> str:
        file_name = str(info.get("file") or "").strip()
        chunk = str(info.get("chunk") or "").strip()
        bd = info.get("bytes_done")
        bt = info.get("bytes_total")
        parts: list[str] = []
        if chunk:
            parts.append(chunk)
        if file_name:
            parts.append(file_name[:28])
        if isinstance(bd, (int, float)) and isinstance(bt, (int, float)) and bt > 0:
            parts.append(f"{100.0 * float(bd) / float(bt):.0f}%")
        return " ".join(parts)

    copy_extra = _short_lane(copy) if copy_on else ""
    merge_extra = _short_lane(merge) if merge_on else ""
    copy_detail_line: str | None = None
    merge_detail_line: str | None = None
    if merge_on and merge:
        merge_short, merge_detail_line = format_merge_detail(
            {
                "output": merge.get("file") or "",
                "batch_cur": None,
                "batch_total": None,
                "inputs": None,
                "elapsed": merge.get("elapsed") or "",
                "camera": "",
            },
            video_dir=video_dir,
        )
        if merge_short:
            merge_extra = merge_short
    if pct_s and import_on and not merge_extra:
        merge_extra = pct_s
    elif pct_s and merge_on:
        merge_extra = f"{pct_s} {merge_extra}".strip()

    prefetch_on = prefetch is not None
    prefetch_extra = ""
    prefetch_detail: str | None = None
    if prefetch_on and log_fallback:
        bits = []
        if log_fallback.get("copy"):
            bits.append(log_fallback["copy"])
        if log_fallback.get("merge"):
            bits.append(log_fallback["merge"])
        prefetch_extra = " · ".join(bits)
        prefetch_detail = log_fallback.get("copy_detail") or log_fallback.get(
            "merge_detail"
        )
    elif prefetch_on:
        prefetch_extra = (
            f"ch.{prefetch.chunk_index} [{prefetch.record_type}]"
            if prefetch.chunk_index
            else f"[{prefetch.record_type}]"
        )
        if prefetch.during_chunk:
            prefetch_extra += f" ∥ publish ch.{prefetch.during_chunk}"

    # Import runs copy ∥ merge — prefer fresh log lines for both lanes.
    if log_fallback and not prefetch_on:
        copy_fb = log_fallback.get("copy") or ""
        if copy_fb:
            m = re.search(r"(\d+)/(\d+)", copy_fb)
            if m and int(m.group(1)) < int(m.group(2)):
                copy_on = True
                copy_extra = copy_fb
                copy_detail_line = log_fallback.get("copy_detail")
                copy_done = False
        if log_fallback.get("merge"):
            merge_on = True
            merge_extra = log_fallback["merge"]
            merge_detail_line = log_fallback.get("merge_detail")
            merge_done = False
        if copy_on or merge_on:
            import_on = True
            compose_on = False
            upload_on = False
            compose_done = False
            video_done = False
    else:
        if copy_on and temp_dir is not None and not copy_detail_line:
            cd = parse_copy_log_detail(temp_dir)
            copy_short, copy_detail_line = format_copy_detail(cd)
            if copy_short and not copy_extra:
                if cd and cd.get("cur") is not None and cd.get("total"):
                    copy_extra = f"{cd['cur']}/{cd['total']} {copy_short}"
                else:
                    copy_extra = copy_short
        if merge_on and temp_dir is not None and not merge_detail_line:
            md = parse_merge_log_detail(temp_dir)
            _, merge_detail_line = format_merge_detail(md, video_dir=video_dir)
            if md and md.get("output") and not merge_extra:
                merge_extra = Path(str(md["output"])).name[:36]

    compose_extra = ""
    compose_detail_line: str | None = None
    compose_wait_lines: list[str] = []
    if compose_on:
        trip_lbl = _trip_display(active_row) if active_row is not None else ""
        log_cd = (
            parse_compose_log_detail(
                temp_dir, since=_compose_log_since(st)
            )
            if temp_dir
            else None
        )
        st_compose = dict(st) if isinstance(st, dict) else {}
        if isinstance(st, dict) and temp_dir is not None:
            trip_pct_raw = st.get("percent")
            chunk_pct = chunk_compose_percent(
                rows, temp_dir, st, video_dir=video_dir
            )
            if chunk_pct is not None:
                st_compose["percent"] = chunk_pct
            if isinstance(trip_pct_raw, (int, float)):
                st_compose["trip_percent"] = float(trip_pct_raw)
        compose_short, compose_detail_line = format_compose_detail(
            st_compose, log_detail=log_cd, trip_label=trip_lbl
        )
        compose_extra = compose_short or (
            (detail[:48] if detail else "")
            or pct_s
            or trip_lbl
        )
        if not compose_detail_line and detail:
            compose_detail_line = detail[:72]
    elif (not stale) and (not compose_done) and (not upload_on) and not idle_complete:
        compose_extra, compose_wait_lines = format_compose_wait(
            temp_dir=temp_dir,
            video_dir=video_dir,
            import_alive=import_alive or import_on,
            compose_on=compose_on,
            compose_done=compose_done,
            upload_on=upload_on,
            st=st,
        )

    upload_extra = ""
    upload_detail_line: str | None = None
    if upload_on:
        up_pct = None
        if active_row is not None and active_row.percent is not None:
            up_pct = float(active_row.percent)
        elif active_row is not None and temp_dir is not None:
            got = _read_upload_percent(
                temp_dir,
                active_row.record_type,
                active_row.chunk_index,
                active_row.trip_index,
            )
            up_pct = float(got) if got is not None else None
        trip_lbl = _trip_display(active_row) if active_row is not None else ""
        log_ud = parse_upload_log_detail(temp_dir) if temp_dir else None
        upload_short, upload_detail_line = format_upload_detail(
            st,
            log_detail=log_ud,
            trip_label=trip_lbl,
            percent_override=up_pct,
        )
        upload_extra = upload_short or " ".join(
            x
            for x in (
                f"{up_pct:.0f}%" if isinstance(up_pct, (int, float)) else pct_s,
                trip_lbl,
            )
            if x
        )
        if not upload_detail_line and detail:
            upload_detail_line = detail[:72]

    def _line(name: str, *, on: bool, done: bool, extra: str = "") -> str:
        if on:
            status = f"► активно {extra}".strip() if extra else "► активно"
        elif done:
            status = f"✓ готово — {extra}" if extra else "✓ готово"
        elif extra:
            status = f"· ждёт — {extra}"
        else:
            status = "· ждёт"
        return f"{name:<8} {status}"

    outcomes = collect_stage_outcomes(
        temp_dir=temp_dir,
        video_dir=video_dir,
        st=st if isinstance(st, dict) else None,
        rows=rows,
        copy_done=copy_done,
        merge_done=merge_done,
        compose_done=compose_done,
        upload_done=video_done,
    )
    if copy_done and outcomes.get("copy") and not copy_on:
        copy_extra = outcomes["copy"]
    if merge_done and outcomes.get("merge") and not merge_on:
        merge_extra = outcomes["merge"]
    if compose_done and outcomes.get("compose") and not compose_on:
        compose_extra = outcomes["compose"]
    if video_done and outcomes.get("upload") and not upload_on:
        upload_extra = outcomes["upload"]
    # During upload: show prior stages as finished-with-result, not bare ✓
    if (upload_on or compose_on or compose_done) and not copy_on and copy_done:
        copy_extra = copy_extra or outcomes.get("copy") or "import copy ок"
    if (upload_on or compose_on or compose_done) and not merge_on and merge_done:
        merge_extra = merge_extra or outcomes.get("merge") or "import merge ок"
    if upload_on and not compose_on and compose_done:
        compose_extra = compose_extra or outcomes.get("compose") or "encode ок"

    diag = diagnose_pipeline_bottleneck(
        temp_dir=temp_dir,
        copy_on=copy_on,
        merge_on=merge_on,
        compose_on=compose_on,
        upload_on=upload_on,
        copy_done=copy_done,
        merge_done=merge_done,
        compose_done=compose_done,
        video_done=video_done,
        import_alive=import_alive,
        stale=stale,
        log_fallback=log_fallback,
        merge_detail_line=merge_detail_line,
        compose_detail_line=compose_detail_line,
        upload_detail_line=upload_detail_line,
        st=st,
        procs=procs or [],
    )

    if compact:
        out = ["этапы:"]
        if prefetch_on:
            if prefetch.active:
                out.append(
                    _line("prefetch", on=True, done=False, extra=prefetch_extra)
                )
            else:
                pause_extra = (
                    f"ch.{prefetch.chunk_index} — {prefetch.skip_reason}"
                    if prefetch.skip_reason
                    else prefetch_extra
                )
                out.append(
                    _line("prefetch", on=False, done=False, extra=pause_extra)
                )
        out.append(_line("copy", on=copy_on, done=copy_done, extra=copy_extra))
        if copy_on and copy_detail_line:
            out.append(f"         {copy_detail_line}")
        out.append(_line("merge", on=merge_on, done=merge_done, extra=merge_extra))
        if merge_on and merge_detail_line:
            out.append(f"         {merge_detail_line}")
        out.append(
            _line("compose", on=compose_on, done=compose_done, extra=compose_extra)
        )
        if compose_on and compose_detail_line:
            out.append(f"         {compose_detail_line}")
        for wl in compose_wait_lines:
            out.append(f"         {wl}")
        out.append(
            _line(
                "upload",
                on=upload_on,
                done=video_done,
                extra=upload_extra,
            )
        )
        if upload_on and upload_detail_line:
            out.append(f"         {upload_detail_line}")
        if log_fallback and (copy_on or merge_on) and stale and not prefetch_on:
            out.append("источник: publish_all.log (status.json устарел)")
        elif prefetch_on and log_fallback:
            out.append("prefetch: publish_all.log (фоновый import следующего чанка)")
        elif stale:
            if video_done or idle_complete:
                out.append(
                    idle_complete_message(temp_dir=temp_dir, rows=rows, st=st)
                    if idle_complete
                    else "готово — нечего заливать"
                )
            else:
                out.append("idle — status.json устарел (см. proc)")
        elif idle_complete:
            out.append(idle_complete_message(temp_dir=temp_dir, rows=rows, st=st))
        if diag:
            out.append(f"диагноз: {diag}")
        return out

    lines = [
        "этапы:",
    ]
    if prefetch_on:
        if prefetch.active:
            lines.append(
                _line("prefetch", on=True, done=False, extra=prefetch_extra)
            )
        else:
            pause_extra = (
                f"ch.{prefetch.chunk_index} — {prefetch.skip_reason}"
                if prefetch.skip_reason
                else prefetch_extra
            )
            lines.append(
                _line("prefetch", on=False, done=False, extra=pause_extra)
            )
        if prefetch_detail:
            lines.append(f"         {prefetch_detail}")
    lines.append(_line("copy", on=copy_on, done=copy_done, extra=copy_extra))
    if copy_on and copy_detail_line:
        lines.append(f"         {copy_detail_line}")
    lines.append(_line("merge", on=merge_on, done=merge_done, extra=merge_extra))
    if merge_on and merge_detail_line:
        lines.append(f"         {merge_detail_line}")
    lines.append(
        _line("compose", on=compose_on, done=compose_done, extra=compose_extra)
    )
    if compose_on and compose_detail_line:
        lines.append(f"         {compose_detail_line}")
    for wl in compose_wait_lines:
        lines.append(f"         {wl}")
    lines.append(
        _line(
            "upload",
            on=upload_on,
            done=video_done,
            extra=upload_extra,
        )
    )
    if upload_on and upload_detail_line:
        lines.append(f"         {upload_detail_line}")
    if log_fallback and (copy_on or merge_on) and stale and not prefetch_on:
        lines.append("источник: publish_all.log (status.json устарел)")
    elif prefetch_on and log_fallback:
        lines.append("prefetch: publish_all.log (фоновый import следующего чанка)")
    elif stale:
        if video_done or idle_complete:
            lines.append(
                idle_complete_message(temp_dir=temp_dir, rows=rows, st=st)
                if idle_complete
                else "готово — нечего заливать"
            )
        else:
            lines.append("idle — status.json устарел (см. proc)")
    elif idle_complete:
        lines.append(idle_complete_message(temp_dir=temp_dir, rows=rows, st=st))
    if diag:
        lines.append(f"диагноз: {diag}")
    return lines


def _format_import_conveyors(st: dict) -> list[str]:
    """Backward-compatible alias (import-only lanes). Prefer _format_pipeline_block."""
    return _format_pipeline_block(st, [])


def _visible_rows(
    rows: list,
    *,
    term_rows: int,
    total: int,
    columns: int = 1,
    compact: bool = False,
) -> tuple[list, str | None]:
    """Collapse a long leading run of done trips so the table fits."""
    # Two columns ≈ half the vertical cost → show roughly 2× before collapsing.
    soft_cap = 14 * max(1, min(2, columns))
    if compact:
        soft_cap = max(4, (term_rows - 14) // max(1, (columns + 1) // 2))
    if (not compact and term_rows >= 36) or len(rows) <= soft_cap:
        return list(rows), None

    leading = 0
    for row in rows:
        if row.status == "done":
            leading += 1
        else:
            break
    if leading <= 3:
        return list(rows), None

    # Keep last done as context, hide the rest of the prefix.
    keep_from = leading - 1
    first_idx = rows[0].overall_index or 1
    last_hidden = rows[keep_from - 1].overall_index or keep_from
    note = f"✓ {first_idx}–{last_hidden}/{total} готово (свёрнуто)"
    return list(rows[keep_from:]), note


def _import_row_progress(
    temp_dir: Path,
    *,
    record_type: str = "",
) -> str:
    """Human-readable Этап text for a trip currently in import (no cryptic «10м»)."""
    snap = _import_progress_from_log(temp_dir, video_dir=temp_dir.parent)
    bits: list[str] = []
    if record_type in ("Parking", "Event", "Normal"):
        bits.append(record_type)
    bits.append("import")
    if snap:
        copy_txt = snap.get("copy") or ""
        frac = _parse_copy_fraction(copy_txt) if copy_txt else None
        if frac:
            bits.append(f"copy {frac[0]}/{frac[1]}")
        elif copy_txt:
            bits.append("copy…")
        md = parse_merge_log_detail(temp_dir)
        if md and md.get("batch_cur") is not None and md.get("batch_total"):
            bits.append(f"merge {md['batch_cur']}/{md['batch_total']}")
        elif snap.get("merge"):
            bits.append("merge…")
        speed = snap.get("copy_detail") or ""
        m = re.search(r"([\d.]+)\s*MB/s", speed)
        if m:
            bits.append(f"~{m.group(1)} MB/s")
    else:
        bits.append("SD→SSD / merge")
    return " · ".join(bits)


def _stage_label(
    status: str,
    *,
    percent: float | None = None,
    stalled: bool = False,
    overall_index: int | None = None,
    overall_total: int | None = None,
    detail: str = "",
) -> str:
    """Single human-readable stage for the Этап column (№ already shows N/M)."""
    if status == "done":
        return "✓"
    if status == "oauth":
        return "OAuth вход"
    if status == "fail":
        return "ошибка"
    if stalled or status == "stall":
        if percent is not None:
            return f"ЗАВИС {percent:.0f}%"
        return "ЗАВИС"
    if status == "upload":
        if percent is not None:
            return f"↑ YouTube {percent:.0f}%"
        return "↑ YouTube …"
    if status == "compose":
        if percent is not None:
            return f"сборка F+B {percent:.0f}%"
        return "сборка F+B"
    if status == "composed":
        return "собрано"
    if status == "import":
        if detail:
            return detail
        if percent is not None:
            return f"import {percent:.0f}%"
        return "import SD→SSD/merge"
    if status == "pending":
        return "ожидание"
    return status


@dataclass
class TripRow:
    key: str
    record_type: str
    chunk_index: int
    trip_index: int
    label: str
    duration_sec: float
    clip_count: int = 0
    status: str = "pending"
    youtube_url: str | None = None
    disk: str = "—"
    progress: str = "—"
    reason: str = "—"
    local_path: str = "—"
    detail: str = ""
    percent: float | None = None
    stalled: bool = False
    trip_start: datetime | None = None
    trip_end: datetime | None = None
    overall_index: int = 0
    chunk_display_index: int = 0
    chunk_total: int = 0
    trips_in_chunk: int = 1


def chunk_display_num(row: TripRow) -> str:
    """YouTube roll counter (ролик M/N), not per-trip index."""
    if row.chunk_display_index and row.chunk_total:
        return f"р{row.chunk_display_index}/{row.chunk_total}"
    if row.overall_index:
        return f"{row.overall_index}"
    return "?"


def chunk_summary_counts(rows: list[TripRow]) -> tuple[int, int, int]:
    """Return (chunks_done, chunk_total, trips_done)."""
    by_chunk: dict[str, list[TripRow]] = {}
    for row in rows:
        key = f"{row.record_type}:{row.chunk_index}"
        by_chunk.setdefault(key, []).append(row)
    chunk_total = len(by_chunk)
    chunks_done = sum(
        1 for chunk_rows in by_chunk.values() if all(r.status == "done" for r in chunk_rows)
    )
    trips_done = sum(1 for r in rows if r.status == "done")
    return chunks_done, chunk_total, trips_done


def _trip_display(row: TripRow) -> str:
    if row.record_type == "Event":
        base = "все события"
    elif row.record_type == "Parking":
        base = "все parking"
    else:
        parts = row.label.split()
        if len(parts) >= 3 and parts[0] == "trip":
            return " ".join(parts[2:])
        return row.label
    if row.clip_count > 0:
        return f"{base} · {row.clip_count} clips"
    return base


def _read_upload_percent(
    temp_dir: Path,
    record_type: str,
    chunk_index: int,
    trip_index: int,
) -> float | None:
    """Best-effort upload % from resumable session file on disk."""
    from youtube_upload import load_upload_session

    part = resolve_compose_trip_path(temp_dir, record_type, chunk_index, trip_index)
    session_path = temp_dir / f"{part.stem}.upload.json"
    if not session_path.is_file():
        session_path = temp_dir / f"trip_{trip_index:02d}.upload.json"
    saved = load_upload_session(session_path)
    if not saved:
        return None
    size = saved.get("size")
    offset = saved.get("offset", 0)
    if not size or int(size) <= 0:
        return None
    return min(99.0, float(offset) * 100.0 / float(size))


def _plan_mtime_for(temp_dir: Path) -> float | None:
    path = temp_dir / "autopilot_plan.json"
    try:
        return path.stat().st_mtime
    except OSError:
        return None


@dataclass
class Dashboard:
    rows: list[TripRow] = field(default_factory=list)
    plan_chunks: list = field(default_factory=list)
    temp_dir: Path = Path("video/Output/.publish_tmp")
    video_dir: Path = Path("video/Output")
    check_disk: Path = Path(".")
    min_free_gb: float = 20.0
    source: Path | None = None
    types: list[str] = field(default_factory=lambda: ["Normal"])
    state_on_sd: bool = True
    enabled: bool = True
    refresh_interval: float = 1.0
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None
    _tty = None
    _lines: int = 0
    _alt_screen: bool = False
    _youtube_ok: bool | None = None
    _youtube_detail: str = "—"
    _youtube_checked_at: float = 0.0
    _upload_health: str = "unknown"
    _upload_health_detail: str = "no uploads yet"
    _upload_health_checked_at: float = 0.0
    _plan_mtime: float | None = None

    def reload_plan_if_changed(self) -> bool:
        """Rebuild trip rows when autopilot_plan.json is updated on disk."""
        from plan_estimate import load_autopilot_plan

        path = self.temp_dir / "autopilot_plan.json"
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return False
        if self._plan_mtime is not None and mtime == self._plan_mtime:
            return False
        chunks = load_autopilot_plan(self.temp_dir)
        if not chunks:
            return False
        try:
            from publish_all_70mai import load_merged_publish_state

            state = load_merged_publish_state(
                self.source or Path("."),
                self.types,
                self.temp_dir,
                state_on_sd=False,
                quiet=True,
            )
        except OSError:
            state = {}
        refreshed = Dashboard.from_plan(
            chunks,
            state,
            temp_dir=self.temp_dir,
            video_dir=self.video_dir,
            check_disk=self.check_disk,
            min_free_gb=self.min_free_gb,
            enabled=self.enabled,
            source=self.source,
            types=self.types,
            state_on_sd=self.state_on_sd,
        )
        self.rows = refreshed.rows
        self.plan_chunks = refreshed.plan_chunks
        self._plan_mtime = mtime
        return True

    @classmethod
    def from_plan(
        cls,
        chunks: list,
        state: dict,
        *,
        temp_dir: Path,
        video_dir: Path,
        check_disk: Path,
        min_free_gb: float,
        enabled: bool = True,
        source: Path | None = None,
        types: list[str] | None = None,
        state_on_sd: bool = True,
    ) -> Dashboard:
        from import_70mai import format_duration
        from plan_estimate import SINGLE_VIDEO_TYPES
        from publish_70mai import get_upload_entry, is_row_uploaded
        from publish_state import youtube_watch_url

        rows: list[TripRow] = []
        chunk_display: dict[str, int] = {}
        chunk_trip_counts: dict[str, int] = {}
        chunk_order: list[str] = []
        for chunk in chunks:
            ck = f"{chunk.record_type}:{chunk.index}"
            if ck not in chunk_display:
                chunk_order.append(ck)
                chunk_display[ck] = len(chunk_order)
            chunk_trip_counts[ck] = len(chunk.trips)
        chunk_total = len(chunk_order)
        for chunk in chunks:
            ck = f"{chunk.record_type}:{chunk.index}"
            for trip_idx, trip in enumerate(chunk.trips, start=1):
                if chunk.record_type in SINGLE_VIDEO_TYPES:
                    label = (
                        "all events"
                        if chunk.record_type == "Event"
                        else "all parking"
                    )
                else:
                    label = f"trip {trip.index} {trip.start:%m-%d %H:%M}"
                key = f"{chunk.record_type}:{chunk.index}:{trip_idx}"
                uploaded = is_row_uploaded(
                    state,
                    chunk.record_type,
                    chunk.index,
                    trip_idx,
                    chunk=chunk,
                )
                entry = get_upload_entry(
                    state, chunk.record_type, chunk.index, trip_idx
                )
                url = None
                if uploaded and entry:
                    url = entry.get("youtube_url")
                    if not url and entry.get("video_id"):
                        url = youtube_watch_url(entry["video_id"])
                merged = _merged_bytes_for_trip(
                    video_dir, chunk.record_type, trip.start, trip.end
                )
                composed = _compose_bytes(
                    temp_dir, chunk.record_type, chunk.index, trip_idx
                )
                if uploaded:
                    disk = "pruned" if merged == 0 else f"merged {_fmt_gb(merged)}"
                    status = "done"
                elif composed > 0:
                    disk = _fmt_gb(composed)
                    status = "composed"
                elif merged > 0:
                    disk = f"merged {_fmt_gb(merged)}"
                    status = "pending"
                else:
                    disk = "clean"
                    status = "pending"
                local_path = _resolve_local_path(
                    temp_dir=temp_dir,
                    video_dir=video_dir,
                    record_type=chunk.record_type,
                    chunk_index=chunk.index,
                    trip_index=trip_idx,
                    status=status,
                    composed_bytes=composed,
                    merged_bytes=merged,
                )
                rows.append(
                    TripRow(
                        key=key,
                        record_type=chunk.record_type,
                        chunk_index=chunk.index,
                        trip_index=trip_idx,
                        label=label,
                        duration_sec=trip.duration_sec,
                        clip_count=int(getattr(trip, "clip_count", 0) or 0),
                        status=status,
                        youtube_url=url,
                        disk=disk,
                        local_path=local_path,
                        trip_start=trip.start,
                        trip_end=trip.end,
                        detail=format_duration(trip.duration_sec),
                        overall_index=len(rows) + 1,
                        chunk_display_index=chunk_display[ck],
                        chunk_total=chunk_total,
                        trips_in_chunk=chunk_trip_counts[ck],
                    )
                )
        return cls(
            rows=rows,
            plan_chunks=list(chunks),
            temp_dir=temp_dir,
            video_dir=video_dir,
            check_disk=check_disk,
            min_free_gb=min_free_gb,
            source=source,
            types=list(types or ["Normal"]),
            state_on_sd=state_on_sd,
            enabled=enabled,
            _plan_mtime=_plan_mtime_for(temp_dir),
        )

    def start(self) -> None:
        if not self.enabled:
            return
        try:
            self._tty = open("/dev/tty", "w", encoding="utf-8")
        except OSError:
            self.enabled = False
            return
        try:
            self._tty.write("\033[?1049h\033[H\033[J")
            self._tty.flush()
            self._alt_screen = True
        except OSError:
            self._alt_screen = False
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._tty is not None:
            try:
                if self._alt_screen:
                    self._tty.write("\033[?1049l")
                else:
                    self._tty.write("\n")
                self._tty.flush()
                self._tty.close()
            except OSError:
                pass
            self._tty = None
            self._alt_screen = False

    def _loop(self) -> None:
        while not self._stop.wait(self.refresh_interval):
            try:
                _backfill_status_from_import_log(self.temp_dir)
            except Exception:
                pass
            try:
                self.reload_plan_if_changed()
            except Exception:
                pass
            self._refresh_youtube_reachability()
            self._refresh_upload_health()
            self._refresh_from_publish_state()
            self._refresh_from_status()
            self.render()

    def _refresh_from_publish_state(self) -> None:
        """Reload uploaded trips + YouTube URLs from host publish state.

        Uses the local cache only so a busy/unresponsive SD cannot freeze the UI.
        Autopilot writes the same state to the host on every save.
        """
        if self.source is None:
            return
        st = resolve_live_status(self.temp_dir, rows=self.rows)
        # Stale status.json must not block marking uploaded trips as done.
        active_key = None if _status_is_stale(st) else _status_active_key(self.rows, st)
        active_phase = (
            ""
            if _status_is_stale(st) or not st
            else str(st.get("phase") or "")
        )
        try:
            from publish_all_70mai import load_merged_publish_state
            from publish_70mai import get_upload_entry, is_row_uploaded
            from publish_state import youtube_watch_url

            state = load_merged_publish_state(
                self.source,
                self.types,
                self.temp_dir,
                # Local only: a busy SD must not freeze the dashboard refresh loop.
                state_on_sd=False,
                quiet=True,
            )
        except OSError:
            return
        for row in self.rows:
            # Live compose/upload/stall — keep overlay from autopilot_status.json
            if (
                _row_is_live_overlay(row, st, active_key)
                and active_phase in ("compose", "upload", "stall", "import", "oauth")
            ):
                continue
            plan_chunk = next(
                (
                    c
                    for c in self.plan_chunks
                    if c.record_type == row.record_type
                    and c.index == row.chunk_index
                ),
                None,
            )
            if not is_row_uploaded(
                state,
                row.record_type,
                row.chunk_index,
                row.trip_index,
                chunk=plan_chunk,
            ):
                continue
            entry = get_upload_entry(
                state, row.record_type, row.chunk_index, row.trip_index
            )
            url = None
            if entry:
                url = entry.get("youtube_url")
                if not url and entry.get("video_id"):
                    url = youtube_watch_url(entry["video_id"])
            row.status = "done"
            row.progress = "✓"
            row.percent = None
            row.stalled = False
            row.reason = "—"
            row.youtube_url = url
            merged = 0
            if row.trip_start is not None and row.trip_end is not None:
                merged = _merged_bytes_for_trip(
                    self.video_dir,
                    row.record_type,
                    row.trip_start,
                    row.trip_end,
                )
            row.disk = "pruned" if merged == 0 else f"merged {_fmt_gb(merged)}"
            row.local_path = _resolve_local_path(
                temp_dir=self.temp_dir,
                video_dir=self.video_dir,
                record_type=row.record_type,
                chunk_index=row.chunk_index,
                trip_index=row.trip_index,
                status="done",
                composed_bytes=0,
                merged_bytes=merged,
                base=self.check_disk,
            )

    def _refresh_youtube_reachability(self) -> None:
        now = time.monotonic()
        if now - self._youtube_checked_at < 30.0:
            return
        self._youtube_checked_at = now
        try:
            from youtube_upload import check_youtube_reachable

            ok, detail = check_youtube_reachable()
        except Exception as exc:
            ok, detail = False, str(exc)[:48]
        self._youtube_ok = ok
        self._youtube_detail = detail

    def _refresh_upload_health(self) -> None:
        now = time.monotonic()
        if now - self._upload_health_checked_at < 5.0:
            return
        self._upload_health_checked_at = now
        from youtube_upload_diagnostics import latest_upload_health

        health, detail = latest_upload_health(
            self.temp_dir / "youtube_upload.diag.jsonl"
        )
        self._upload_health = health
        self._upload_health_detail = detail

    def _refresh_from_status(self) -> None:
        st = resolve_live_status(self.temp_dir, rows=self.rows)
        reasons = read_trip_reasons(self.temp_dir)
        # Ignore ghost compose/upload from an old status.json.
        active_key = None if _status_is_stale(st) else _status_active_key(self.rows, st)
        for row in self.rows:
            composed = _row_compose_bytes(
                self.temp_dir, row, active_key=active_key
            )
            merged_bytes = 0
            if row.trip_start is not None and row.trip_end is not None:
                merged_bytes = _merged_bytes_for_trip(
                    self.video_dir,
                    row.record_type,
                    row.trip_start,
                    row.trip_end,
                )
            row.local_path = _resolve_local_path(
                temp_dir=self.temp_dir,
                video_dir=self.video_dir,
                record_type=row.record_type,
                chunk_index=row.chunk_index,
                trip_index=row.trip_index,
                status=row.status,
                composed_bytes=composed,
                merged_bytes=merged_bytes,
                base=self.check_disk,
            )
            saved = reasons.get(row.key, {})
            saved_reason = saved.get("reason", "") if isinstance(saved, dict) else ""
            saved_phase = saved.get("phase", "") if isinstance(saved, dict) else ""

            if _row_is_live_overlay(row, st, active_key) and st:
                phase = st.get("phase") or row.status
                if phase not in LIVE_STATUS_PHASES:
                    continue
                row.status = phase
                stalled = bool(st.get("stalled"))
                if stalled:
                    row.status = "stall"
                pct = st.get("percent")
                if isinstance(pct, (int, float)):
                    pct_f: float | None = float(pct)
                else:
                    pct_f = None
                # Row shows per-trip %; chunk-weighted % stays in the pipeline header.
                if phase == "upload" and pct_f is None:
                    pct_f = _read_upload_percent(
                        self.temp_dir,
                        row.record_type,
                        row.chunk_index,
                        row.trip_index,
                    )
                if phase == "import":
                    try:
                        row.progress = _import_row_progress(
                            self.temp_dir, record_type=row.record_type
                        )
                    except Exception:
                        row.progress = "import SD→SSD/merge"
                else:
                    row.progress = _stage_label(
                        row.status,
                        percent=pct_f,
                        stalled=stalled,
                    )
                row.percent = pct_f
                row.stalled = stalled
                live_reason = (st.get("reason") or "").strip()
                if live_reason:
                    row.reason = live_reason
                elif stalled:
                    row.reason = "ffmpeg завис (нет прогресса)"
                elif row.status in ("compose", "upload", "import"):
                    row.reason = "—"
                else:
                    row.reason = saved_reason or "—"
                if phase == "upload" and st.get("youtube_url"):
                    row.youtube_url = st["youtube_url"]
                if phase in ("compose", "upload", "stall") and composed > 0:
                    row.disk = _fmt_gb(composed)
                elif phase == "import" and merged_bytes > 0:
                    row.disk = f"merged {_fmt_gb(merged_bytes)}"
                continue

            if row.status == "done":
                row.progress = "✓"
                row.percent = None
                row.stalled = False
                row.reason = "—"
            elif row.status == "fail" or saved_phase == "fail":
                row.status = "fail"
                row.progress = "ошибка"
                row.percent = None
                row.stalled = False
                row.reason = saved_reason or "ошибка"
            else:
                # Clear stale live overlay when another trip is active.
                if row.status in ("compose", "upload", "stall", "oauth", "import"):
                    row.status = "pending"
                if composed > 0:
                    row.status = "composed"
                    row.disk = _fmt_gb(composed)
                row.progress = _stage_label(row.status)
                row.percent = None
                row.stalled = False
                row.reason = saved_reason or "—"

    def render(self) -> None:
        if not self.enabled or self._tty is None:
            return
        view = _load_dashboard_view()
        view.render(self)


def _load_dashboard_view():
    """Import/reload autopilot_dashboard_view.py when its mtime changes."""
    import importlib
    import sys

    import autopilot_dashboard_view as view

    path = Path(view.__file__).resolve()
    try:
        st = path.stat()
        fp = (st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))
    except OSError:
        return view
    prev = getattr(_load_dashboard_view, "_fp", None)
    if prev is not None and fp != prev:
        view = importlib.reload(view)
        try:
            sys.stderr.write(f"[dashboard] view reloaded ({path.name})\n")
            sys.stderr.flush()
        except OSError:
            pass
        _load_dashboard_view._note = (  # type: ignore[attr-defined]
            f"view reload {datetime.now():%H:%M:%S}"
        )
    _load_dashboard_view._fp = fp  # type: ignore[attr-defined]
    return view


def _dashboard_watch_paths() -> list[Path]:
    here = Path(__file__).resolve()
    return [
        here,
        here.with_name("autopilot_dashboard_view.py"),
    ]


def _file_fingerprint(path: Path) -> tuple[int, int, int]:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size), int(getattr(st, "st_ino", 0)))
    except OSError:
        return (-1, -1, -1)


def _dashboard_supervisor(argv: list[str]) -> int:
    """Keep one long-lived parent; respawn --worker when dashboard sources change."""
    import signal
    import sys

    watch = [p.resolve() for p in _dashboard_watch_paths()]
    fingerprints: dict[str, tuple[int, int, int]] = {
        str(path): _file_fingerprint(path) for path in watch
    }

    worker_argv = [sys.executable, str(Path(__file__).resolve()), "--worker", *argv[1:]]
    child: subprocess.Popen | None = None

    def _stop_child() -> None:
        nonlocal child
        if child is None or child.poll() is not None:
            return
        child.send_signal(signal.SIGTERM)
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=3)

    def _on_signal(signum: int, _frame: object) -> None:
        _stop_child()
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    sys.stderr.write(
        "[dashboard] auto-reload: правьте lib/autopilot_dashboard_view.py "
        "(экран) или lib/autopilot_dashboard.py — воркер перезапустится сам\n"
    )
    sys.stderr.flush()

    while True:
        # Re-read fingerprints right before spawn so we don't miss edits
        # that landed during the previous worker shutdown.
        fingerprints = {str(path): _file_fingerprint(path) for path in watch}
        child = subprocess.Popen(worker_argv)  # noqa: S603 — controlled argv
        reload = False
        changed_name = ""
        while child.poll() is None:
            time.sleep(0.4)
            for path in watch:
                key = str(path)
                fp = _file_fingerprint(path)
                if fp != fingerprints.get(key, (-1, -1, -1)):
                    fingerprints[key] = fp
                    changed_name = path.name
                    reload = True
                    break
            if reload:
                sys.stderr.write(
                    f"\n[dashboard] файл изменён ({changed_name}) — перезапуск…\n"
                )
                sys.stderr.flush()
                _stop_child()
                time.sleep(0.2)
                break
        else:
            # Worker exited on its own (crash or clean exit).
            code = child.returncode if child is not None else 0
            if code == 0:
                return 0
            sys.stderr.write(
                f"\n[dashboard] воркер упал (exit {code}) — перезапуск через 1с…\n"
            )
            sys.stderr.flush()
            time.sleep(1.0)
            continue


def main() -> int:
    """Standalone dashboard: reads status/state from disk only (no autopilot process)."""
    import argparse
    import signal
    import sys

    # Parent watches files and respawns --worker on change (no manual restart).
    if "--worker" not in sys.argv:
        return _dashboard_supervisor(sys.argv)

    from plan_estimate import DEFAULT_SESSION_GAP
    from project_env import ensure_venv_python

    ensure_venv_python()

    from publish_all_70mai import (
        DEFAULT_TEMP_DIR,
        DEFAULT_TYPES,
        DEFAULT_VIDEO_DIR,
        IMPORT_CHUNK_MINUTES,
        aggregate_plan,
        find_sd_card,
        load_merged_publish_state,
        wait_for_sd,
    )

    parser = argparse.ArgumentParser(
        description=(
            "Live autopilot dashboard (standalone). Prefers host-local "
            "autopilot_plan.json + publish_*.state.json so a busy SD import "
            "cannot freeze the UI. Use --scan-sd to rebuild the plan from the card."
        ),
    )
    parser.add_argument(
        "--worker",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--source",
        type=Path,
        help="70mai SD mount (auto-detect /Volumes if omitted)",
    )
    parser.add_argument(
        "--wait",
        action="store_true",
        help="Wait until SD card is inserted before building the trip table",
    )
    parser.add_argument(
        "--types",
        nargs="+",
        default=DEFAULT_TYPES,
        choices=["Normal", "Event", "Parking"],
        metavar="TYPE",
    )
    parser.add_argument("--video-dir", type=Path, default=DEFAULT_VIDEO_DIR)
    parser.add_argument("--temp-dir", type=Path, default=DEFAULT_TEMP_DIR)
    parser.add_argument(
        "--no-state-on-sd",
        action="store_true",
        help="Read publish state from host cache only (default for live refresh)",
    )
    parser.add_argument(
        "--scan-sd",
        action="store_true",
        help="Rebuild trip plan by scanning the SD (slow/hangs while import runs)",
    )
    parser.add_argument(
        "--min-free-gb",
        type=float,
        default=20.0,
        metavar="GB",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=1.0,
        metavar="SEC",
        help="Refresh interval (default: 1)",
    )
    parser.add_argument(
        "--session-gap",
        type=float,
        default=DEFAULT_SESSION_GAP,
        help="Session gap for trip plan (match autopilot)",
    )
    args = parser.parse_args()

    from plan_estimate import load_autopilot_plan, save_autopilot_plan

    source: Path | None
    if args.wait:
        print("Waiting for SD card…", flush=True)
        source = wait_for_sd()
    elif args.source is not None:
        source = args.source.resolve()
    else:
        source = find_sd_card()

    ffprobe = shutil.which("ffprobe") or "ffprobe"

    chunks = None if args.scan_sd else load_autopilot_plan(args.temp_dir)
    if chunks:
        n_trips = sum(len(c.trips) for c in chunks)
        print(
            f"Loaded cached plan: {n_trips} trip(s) in {len(chunks)} chunk(s) "
            f"({args.temp_dir / 'autopilot_plan.json'})",
            flush=True,
        )
        if source is None:
            source = Path("/Volumes/Untitled")
    else:
        if source is None:
            print(
                "SD card not found and no cached plan — "
                "use --source /Volumes/Untitled, --wait, or run autopilot first",
                file=sys.stderr,
            )
            return 1
        print(
            "No cached plan — scanning SD (may stall while import is busy)…",
            flush=True,
        )
        _trips, chunks, _dur, _total, _pending = aggregate_plan(
            source,
            args.types,
            args.temp_dir,
            state_on_sd=not args.no_state_on_sd,
            ffprobe=ffprobe,
            chunk_minutes=IMPORT_CHUNK_MINUTES,
            session_gap=args.session_gap,
        )
        if chunks:
            save_autopilot_plan(
                args.temp_dir,
                source=source,
                types=args.types,
                chunks=chunks,
                chunk_minutes=IMPORT_CHUNK_MINUTES,
                session_gap=args.session_gap,
            )
            print(
                f"Cached plan written: {args.temp_dir / 'autopilot_plan.json'}",
                flush=True,
            )

    if not chunks:
        print("No trips in plan (empty SD or wrong --types?)", file=sys.stderr)
        return 1

    assert source is not None
    print("Loading local publish state…", flush=True)
    merged_state = load_merged_publish_state(
        source, args.types, args.temp_dir, state_on_sd=False, quiet=True
    )
    dashboard = Dashboard.from_plan(
        chunks,
        merged_state,
        temp_dir=args.temp_dir,
        video_dir=args.video_dir,
        check_disk=Path("."),
        min_free_gb=args.min_free_gb,
        enabled=True,
        source=source,
        types=args.types,
        state_on_sd=False,
    )
    dashboard.refresh_interval = args.interval
    dashboard.start()
    if not dashboard.enabled:
        print("Cannot open /dev/tty — run in a real terminal (not piped)", file=sys.stderr)
        return 1

    dashboard._refresh_youtube_reachability()
    dashboard._refresh_upload_health()
    dashboard._refresh_from_publish_state()
    dashboard._refresh_from_status()
    dashboard.render()

    stop = threading.Event()

    def _shutdown(*_args: object) -> None:
        dashboard.stop()
        stop.set()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    stop.wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
