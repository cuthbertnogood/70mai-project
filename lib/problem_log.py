#!/usr/bin/env python3
"""Persistent problem / bottleneck log derived from Autopilot work logs.

Reads ``publish_all.log``, ``repair_log.jsonl``, ``bad_clips.jsonl``,
YouTube upload diagnostics, and live conveyor status; appends structured
entries to ``problems.jsonl`` and exposes a compact analysis for the
Dashboard («Проблемы / узкие места»).
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROBLEMS_LOG_FILENAME = "problems.jsonl"
PROBLEMS_CURSOR_FILENAME = "problems_scan_cursor.json"
PROBLEMS_ANALYSIS_FILENAME = "problems_analysis.json"

# Keep the on-disk log bounded for long Autopilot sessions.
_MAX_LOG_LINES = 2000
_DEFAULT_UI_LIMIT = 12
_BOTTLENECK_DEDUP_SEC = 120
# Background scan while Autopilot (or dashboard-only) is up.
DEFAULT_WATCH_INTERVAL_SEC = 15.0
# UI may skip re-scan when background analysis is newer than this.
_ANALYSIS_FRESH_SEC = DEFAULT_WATCH_INTERVAL_SEC * 2

_FAIL_RE = re.compile(
    r"(?:ERROR:|✗ merge failed|Import failed|Import had merge failure|"
    r"\[repair\] retry|ffprobe validation:|forcing import rebuild|"
    r"auto-retry|Upload failed|compose failed|"
    r"OAuth (?:credentials not found|error|failed)|quota exceeded|"
    r"Disk (?:free|full)|disk low|no space|RuntimeError:|"
    r"stall(?:ed)?|watchdog)",
    re.I,
)

_BOTTLENECK_RE = re.compile(
    r"(?:узкое место|ждёт (?:copy|merge|данные)|"
    r"ahead полный|merge ждёт|copy простаивает|"
    r"SD→SSD.*медлен|throughput below|slow|"
    r"waiting for (?:copy|merge|encode|upload))",
    re.I,
)

_INFO_NOISE_RE = re.compile(
    r"(?:upload ready|OK to proceed|QUOTA NOTE:|OAuth \(SD\):|"
    r"Waiting for 70mai SD card|poll every)",
    re.I,
)

_KIND_RANK = {
    "error": 0,
    "bad_clip": 1,
    "repair": 2,
    "upload": 3,
    "stall": 4,
    "warn": 5,
    "bottleneck": 6,
}

_RECOMMENDATIONS: dict[str, str] = {
    "error": "Смотри publish_all.log вокруг метки ERROR / merge failed; Repair при устойчивом сбое.",
    "bad_clip": "Битые клипы удалены с SD; merge идёт без них. Проверь карту/ридер если поток большой.",
    "repair": "Self-healing уже сработал (repair_log). Повторяющиеся code → смотри pipeline_repair.",
    "upload": "Сбой/тормоза YouTube: resume-upload, сеть/VPN, дневная квота (~6).",
    "stall": "Лог/статус затихли — проверь proc и publish_all.log; возможен зависающий ffmpeg.",
    "warn": "Предупреждение пайплайна (auto-retry / rebuild). Обычно лечится следующим проходом.",
    "bottleneck": "Узкое место этапа: ускоряй самый медленный конвейер (SD copy / concat / encode / upload).",
}


def problem_log_path(temp_dir: Path) -> Path:
    return temp_dir / PROBLEMS_LOG_FILENAME


def problem_cursor_path(temp_dir: Path) -> Path:
    return temp_dir / PROBLEMS_CURSOR_FILENAME


def problem_analysis_path(temp_dir: Path) -> Path:
    return temp_dir / PROBLEMS_ANALYSIS_FILENAME


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_now_display() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _fingerprint(*parts: str) -> str:
    raw = "|".join(p.strip() for p in parts if p is not None)
    return hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def _load_cursor(temp_dir: Path) -> dict[str, Any]:
    path = problem_cursor_path(temp_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_cursor(temp_dir: Path, data: dict[str, Any]) -> None:
    temp_dir.mkdir(parents=True, exist_ok=True)
    path = problem_cursor_path(temp_dir)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _tail_bytes(path: Path, *, max_bytes: int = 200_000) -> str:
    if not path.is_file():
        return ""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            raw = fh.read()
    except OSError:
        return ""
    return raw.decode("utf-8", errors="replace")


def _read_jsonl_tail(path: Path, *, limit: int = 40) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in lines[-limit:]:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def _recent_fingerprints(temp_dir: Path, *, limit: int = 200) -> set[str]:
    fps: set[str] = set()
    for entry in _read_jsonl_tail(problem_log_path(temp_dir), limit=limit):
        fp = str(entry.get("fingerprint") or "")
        if fp:
            fps.add(fp)
    return fps


def _classify_log_line(body: str) -> str | None:
    if _INFO_NOISE_RE.search(body):
        return None
    if _BOTTLENECK_RE.search(body):
        return "bottleneck"
    if re.search(r"auto-retry|forcing import rebuild|Import had merge failure", body, re.I):
        return "warn"
    if re.search(r"stall|завис|нет свежего", body, re.I):
        return "stall"
    if _FAIL_RE.search(body):
        if re.search(r"upload|youtube|oauth|quota", body, re.I):
            return "upload"
        return "error"
    return None


def append_problem(
    temp_dir: Path,
    *,
    kind: str,
    message: str,
    source: str,
    code: str = "",
    detail: str = "",
    fingerprint: str = "",
    ts: str | None = None,
) -> bool:
    """Append one problem entry. Returns False if fingerprint already logged."""
    message = (message or "").strip()
    if not message:
        return False
    fp = fingerprint or _fingerprint(kind, code, message, source)
    if fp in _recent_fingerprints(temp_dir):
        return False
    entry = {
        "ts": ts or _utc_now(),
        "kind": kind,
        "code": code,
        "message": message[:240],
        "detail": (detail or "")[:240],
        "source": source,
        "fingerprint": fp,
    }
    temp_dir.mkdir(parents=True, exist_ok=True)
    path = problem_log_path(temp_dir)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    _trim_log(path)
    return True


def _trim_log(path: Path) -> None:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    if len(lines) <= _MAX_LOG_LINES:
        return
    keep = lines[-_MAX_LOG_LINES :]
    path.write_text("\n".join(keep) + "\n", encoding="utf-8")


def _scan_publish_log(temp_dir: Path, cursor: dict[str, Any]) -> int:
    path = temp_dir / "publish_all.log"
    if not path.is_file():
        return 0
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    offset = int(cursor.get("publish_all_offset") or 0)
    if offset > size:
        offset = 0
    added = 0
    try:
        with path.open("rb") as fh:
            fh.seek(offset)
            chunk = fh.read()
            new_offset = fh.tell()
    except OSError:
        return 0
    if offset == 0 and new_offset > 240_000:
        # First scan on a huge log: only the fresh tail.
        text = _tail_bytes(path, max_bytes=200_000)
        new_offset = size
    else:
        text = chunk.decode("utf-8", errors="replace")
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        ts = ""
        body = line
        if len(line) > 20 and line[4] == "-" and line[10] == " " and line[13] == ":":
            ts, body = line[:19], line[20:].lstrip()
        kind = _classify_log_line(body)
        if kind is None:
            continue
        # Skip merge progress noise that mentions fail counts.
        if "Merge [" in body and "fail " in body and "ERROR" not in body:
            continue
        iso_ts = None
        if ts:
            try:
                dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").astimezone()
                iso_ts = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                iso_ts = None
        if append_problem(
            temp_dir,
            kind=kind,
            message=body[:200],
            source="publish_all.log",
            fingerprint=_fingerprint(kind, body),
            ts=iso_ts,
        ):
            added += 1
    cursor["publish_all_offset"] = new_offset
    return added


def _scan_repair_log(temp_dir: Path, cursor: dict[str, Any]) -> int:
    path = temp_dir / "repair_log.jsonl"
    if not path.is_file():
        return 0
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    prev = int(cursor.get("repair_log_size") or 0)
    if size == prev and prev > 0:
        return 0
    entries = _read_jsonl_tail(path, limit=30)
    added = 0
    for entry in entries:
        action = str(entry.get("action") or "")
        code = str(entry.get("code") or "")
        detail = str(entry.get("detail") or "").strip()
        rec = str(entry.get("record_type") or "")
        cam = str(entry.get("camera") or "")
        where = "/".join(p for p in (rec, cam) if p)
        kind = "bad_clip" if code == "bad_clip_skip" or action == "bad_clip" else "repair"
        head = f"{action or 'repair'} {code}".strip()
        if where:
            head += f" {where}"
        if detail:
            head += f": {detail}"
        if append_problem(
            temp_dir,
            kind=kind,
            message=head[:200],
            source="repair_log.jsonl",
            code=code,
            detail=detail,
            fingerprint=_fingerprint(
                kind, code, action, detail, where, str(entry.get("ts") or "")
            ),
            ts=str(entry.get("ts") or "") or None,
        ):
            added += 1
    cursor["repair_log_size"] = size
    return added


def _scan_bad_clips(temp_dir: Path, cursor: dict[str, Any]) -> int:
    path = temp_dir / "bad_clips.jsonl"
    if not path.is_file():
        return 0
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    prev = int(cursor.get("bad_clips_size") or 0)
    if size == prev and prev > 0:
        return 0
    entries = _read_jsonl_tail(path, limit=30)
    added = 0
    for entry in entries:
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
        if append_problem(
            temp_dir,
            kind="bad_clip",
            message=head[:200],
            source="bad_clips.jsonl",
            code="bad_clip",
            detail=reason,
            fingerprint=_fingerprint(
                "bad_clip", name, reason, action, str(entry.get("ts") or "")
            ),
            ts=_maybe_iso(str(entry.get("ts") or "")),
        ):
            added += 1
    cursor["bad_clips_size"] = size
    return added


def _maybe_iso(raw: str) -> str | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.endswith("Z") or "+" in raw[10:]:
        return raw
    try:
        dt = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S").astimezone()
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return raw


def _scan_upload_diag(temp_dir: Path, cursor: dict[str, Any]) -> int:
    path = temp_dir / "youtube_upload.diag.jsonl"
    if not path.is_file():
        return 0
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    prev = int(cursor.get("upload_diag_size") or 0)
    if size == prev and prev > 0:
        return 0
    interesting = {
        "error",
        "failed",
        "upload_failed",
        "end_failed",
        "auth_error",
        "slow_chunk",
        "warning",
        "retry",
    }
    added = 0
    for entry in _read_jsonl_tail(path, limit=40):
        event = str(entry.get("event") or "")
        err = str(
            entry.get("error")
            or entry.get("message")
            or entry.get("classification")
            or ""
        )
        if event not in interesting and not err:
            continue
        if event in {"chunk_ok", "upload_start", "session_created", "upload_success", "progress"}:
            continue
        code = str(entry.get("classification") or entry.get("code") or event)
        kind = "upload"
        mbps = entry.get("throughput_mbps") or entry.get("avg_mbps")
        if event == "slow_chunk" or (
            isinstance(mbps, (int, float)) and float(mbps) < 1.0 and event != "retry"
        ):
            kind = "bottleneck"
            code = code or "slow_throughput"
        elif event == "retry":
            kind = "warn"
        msg_body = err or event
        if append_problem(
            temp_dir,
            kind=kind,
            message=f"upload {event}: {msg_body}"[:200],
            source="youtube_upload.diag.jsonl",
            code=code,
            detail=str(entry.get("video") or entry.get("upload_id") or ""),
            fingerprint=_fingerprint(
                kind, event, msg_body, code, str(entry.get("ts") or "")
            ),
            ts=str(entry.get("ts") or "") or None,
        ):
            added += 1
    cursor["upload_diag_size"] = size
    return added


def _record_live_bottleneck(temp_dir: Path, cursor: dict[str, Any]) -> int:
    """Derive a bottleneck entry from autopilot_status conveyors when possible."""
    status_path = temp_dir / "autopilot_status.json"
    if not status_path.is_file():
        return 0
    try:
        st = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(st, dict):
        return 0
    if st.get("stalled"):
        reason = str(st.get("reason") or "stalled")
        msg = f"stall: {reason}"
        fp = _fingerprint("stall", reason, str(st.get("phase") or ""))
        last_fp = str(cursor.get("last_bottleneck_fp") or "")
        last_ts = float(cursor.get("last_bottleneck_mono") or 0)
        now = datetime.now().timestamp()
        if fp == last_fp and (now - last_ts) < _BOTTLENECK_DEDUP_SEC:
            return 0
        if append_problem(
            temp_dir,
            kind="stall",
            message=msg[:200],
            source="autopilot_status.json",
            code="stalled",
            fingerprint=fp,
        ):
            cursor["last_bottleneck_fp"] = fp
            cursor["last_bottleneck_mono"] = now
            return 1
        return 0

    conveyors = st.get("conveyors") if isinstance(st.get("conveyors"), dict) else {}
    copy = conveyors.get("copy") if isinstance(conveyors.get("copy"), dict) else {}
    merge = conveyors.get("merge") if isinstance(conveyors.get("merge"), dict) else {}
    copy_on = bool(copy.get("active"))
    merge_on = bool(merge.get("active"))
    phase = str(st.get("phase") or "")
    bottleneck = ""
    note = ""
    if copy_on and not merge_on and phase == "import":
        bottleneck = "copy SD→SSD"
        note = str(copy.get("detail") or copy.get("file") or "")
    elif merge_on and not copy_on and phase == "import":
        bottleneck = "merge concat"
        note = str(merge.get("detail") or merge.get("file") or "")
    elif copy_on and merge_on:
        bottleneck = "copy+merge параллельно"
        note = "оба конвейера активны"
    elif phase == "compose":
        bottleneck = "compose F+B"
        note = str(st.get("detail") or "")
    elif phase == "upload":
        bottleneck = "upload YouTube"
        note = str(st.get("detail") or "")
    else:
        return 0
    msg = f"узкое место: {bottleneck}"
    if note:
        msg += f" — {note}"
    fp = _fingerprint("bottleneck", bottleneck, phase)
    last_fp = str(cursor.get("last_bottleneck_fp") or "")
    last_ts = float(cursor.get("last_bottleneck_mono") or 0)
    now = datetime.now().timestamp()
    if fp == last_fp and (now - last_ts) < _BOTTLENECK_DEDUP_SEC:
        return 0
    if append_problem(
        temp_dir,
        kind="bottleneck",
        message=msg[:200],
        source="autopilot_status.json",
        code="bottleneck",
        detail=note[:200],
        fingerprint=fp,
    ):
        cursor["last_bottleneck_fp"] = fp
        cursor["last_bottleneck_mono"] = now
        return 1
    return 0


def sync_problem_log(temp_dir: Path, *, source: Path | None = None) -> int:
    """Scan work logs and append new problem entries. Returns count added."""
    del source  # reserved for future SD-side bad_clips merge
    cursor = _load_cursor(temp_dir)
    added = 0
    added += _scan_publish_log(temp_dir, cursor)
    added += _scan_repair_log(temp_dir, cursor)
    added += _scan_bad_clips(temp_dir, cursor)
    added += _scan_upload_diag(temp_dir, cursor)
    added += _record_live_bottleneck(temp_dir, cursor)
    cursor["synced_at"] = _utc_now()
    _save_cursor(temp_dir, cursor)
    return added


def _entry_sort_key(entry: dict[str, Any]) -> str:
    """ISO-ish timestamp for ordering (missing → empty → sorts first)."""
    return str(entry.get("ts") or "")


def _is_noise_entry(entry: dict[str, Any]) -> bool:
    msg = str(entry.get("message") or "")
    return bool(_INFO_NOISE_RE.search(msg))


def read_recent_problems(
    temp_dir: Path, *, limit: int = _DEFAULT_UI_LIMIT
) -> list[dict[str, Any]]:
    # Read a wider tail, then pick the newest by event time (not append order).
    entries = [
        e
        for e in _read_jsonl_tail(problem_log_path(temp_dir), limit=max(limit * 8, 80))
        if not _is_noise_entry(e)
    ]
    entries.sort(key=_entry_sort_key)
    return entries[-limit:]


def analyze_problem_log(temp_dir: Path) -> dict[str, Any]:
    """Aggregate counts / top kinds / recommendation from problems.jsonl."""
    entries = [
        e
        for e in _read_jsonl_tail(problem_log_path(temp_dir), limit=500)
        if not _is_noise_entry(e)
    ]
    entries_by_time = sorted(entries, key=_entry_sort_key)
    counts: Counter[str] = Counter()
    codes: Counter[str] = Counter()
    latest_bottleneck = ""
    latest_error = ""
    for entry in entries_by_time:
        kind = str(entry.get("kind") or "warn")
        counts[kind] += 1
        code = str(entry.get("code") or "")
        if code:
            codes[code] += 1
        msg = str(entry.get("message") or "")
        if kind == "bottleneck" and msg:
            latest_bottleneck = msg
        if kind in {"error", "upload", "stall"} and msg:
            latest_error = msg

    # Prefer the most recent window (by event time) for "what to do now".
    recent = entries_by_time[-20:] if entries_by_time else []
    recent_counts: Counter[str] = Counter(
        str(e.get("kind") or "warn") for e in recent
    )
    top_kind = ""
    pool = recent_counts or counts
    if pool:
        top_kind = sorted(
            pool.items(), key=lambda kv: (_KIND_RANK.get(kv[0], 99), -kv[1])
        )[0][0]
    recommendation = _RECOMMENDATIONS.get(top_kind, "")

    analysis = {
        "updated_at": _utc_now(),
        "total": sum(counts.values()),
        "counts": dict(counts),
        "top_codes": codes.most_common(8),
        "top_kind": top_kind,
        "latest_bottleneck": latest_bottleneck,
        "latest_error": latest_error,
        "recommendation": recommendation,
        "display_ts": _local_now_display(),
    }
    try:
        temp_dir.mkdir(parents=True, exist_ok=True)
        problem_analysis_path(temp_dir).write_text(
            json.dumps(analysis, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass
    return analysis


def format_problem_line(entry: dict[str, Any]) -> str:
    kind = str(entry.get("kind") or "?")
    msg = str(entry.get("message") or "").strip()
    ts = str(entry.get("ts") or "")
    display_ts = ""
    if ts:
        try:
            raw = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is not None:
                dt = dt.astimezone()
            display_ts = dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            display_ts = ts[:19]
    head = f"[{kind}]"
    if display_ts:
        return f"{display_ts} {head} {msg}"[:180]
    return f"{head} {msg}"[:180]


def collect_problem_lines(
    temp_dir: Path, *, limit: int = _DEFAULT_UI_LIMIT
) -> list[str]:
    return [format_problem_line(e) for e in read_recent_problems(temp_dir, limit=limit)]


def _load_saved_analysis(temp_dir: Path) -> dict[str, Any] | None:
    path = problem_analysis_path(temp_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _analysis_age_sec(temp_dir: Path) -> float | None:
    path = problem_analysis_path(temp_dir)
    if not path.is_file():
        return None
    try:
        return max(0.0, datetime.now().timestamp() - path.stat().st_mtime)
    except OSError:
        return None


def analysis_is_fresh(
    temp_dir: Path, *, max_age_sec: float = _ANALYSIS_FRESH_SEC
) -> bool:
    age = _analysis_age_sec(temp_dir)
    return age is not None and age <= max_age_sec


def collect_problem_payload(
    temp_dir: Path,
    *,
    source: Path | None = None,
    limit: int = _DEFAULT_UI_LIMIT,
    sync: bool | None = None,
) -> dict[str, Any]:
    """Return Dashboard fields.

    ``sync=None`` (default): re-scan only when saved analysis is stale —
    background watcher is the primary updater; UI polls stay cheap.
    ``sync=True`` forces a scan; ``sync=False`` only reads disk.
    """
    do_sync = bool(sync) if sync is not None else not analysis_is_fresh(temp_dir)
    analysis: dict[str, Any]
    if do_sync:
        try:
            sync_problem_log(temp_dir, source=source)
        except Exception:
            pass
        try:
            analysis = analyze_problem_log(temp_dir)
        except Exception:
            analysis = {}
    else:
        analysis = _load_saved_analysis(temp_dir) or {}
        if not analysis:
            try:
                analysis = analyze_problem_log(temp_dir)
            except Exception:
                analysis = {}
    if not analysis:
        analysis = {
            "total": 0,
            "counts": {},
            "top_codes": [],
            "top_kind": "",
            "latest_bottleneck": "",
            "latest_error": "",
            "recommendation": "",
        }
    entries = read_recent_problems(temp_dir, limit=limit)
    return {
        "lines": [format_problem_line(e) for e in entries],
        "entries": entries,
        "analysis": analysis,
    }


def refresh_problem_log(
    temp_dir: Path, *, source: Path | None = None
) -> dict[str, Any]:
    """One background tick: sync work logs → rewrite analysis JSON."""
    added = 0
    try:
        added = sync_problem_log(temp_dir, source=source)
    except Exception:
        pass
    try:
        analysis = analyze_problem_log(temp_dir)
    except Exception:
        analysis = {"total": 0, "counts": {}, "added": added}
    if not isinstance(analysis, dict):
        return {"added": added, "mode": "background"}
    analysis = dict(analysis)
    analysis["added"] = added
    analysis["mode"] = "background"
    try:
        temp_dir.mkdir(parents=True, exist_ok=True)
        problem_analysis_path(temp_dir).write_text(
            json.dumps(analysis, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass
    return analysis


def start_problem_log_watcher(
    temp_dir: Path,
    stop_event: threading.Event,
    *,
    interval_sec: float = DEFAULT_WATCH_INTERVAL_SEC,
    source_fn: Callable[[], Path | None] | None = None,
) -> threading.Thread:
    """Daemon thread: keep ``problems.jsonl`` / analysis fresh without UI polls."""

    def _source() -> Path | None:
        if source_fn is None:
            return None
        try:
            return source_fn()
        except Exception:
            return None

    def _loop() -> None:
        # Immediate first pass so analysis exists before the first interval.
        refresh_problem_log(temp_dir, source=_source())
        while not stop_event.wait(timeout=max(2.0, float(interval_sec))):
            refresh_problem_log(temp_dir, source=_source())
        refresh_problem_log(temp_dir, source=_source())

    thread = threading.Thread(
        target=_loop,
        name="problem-log-watcher",
        daemon=True,
    )
    thread.start()
    return thread
