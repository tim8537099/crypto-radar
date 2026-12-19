"""狀態檔與事件紀錄的讀寫。"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time

log = logging.getLogger(__name__)


class StateError(Exception):
    """狀態檔存在但讀不懂。刻意不自動重置：重置會造成掃描空窗與重複推播，需人工處理。"""


def _default_state() -> dict:
    return {"last_scan_end_ms": None, "cooldowns": {}, "retry_from": {}, "gaps": []}


_FIELD_TYPES = {"cooldowns": dict, "retry_from": dict, "gaps": list}


def load_state(path: str) -> dict:
    if not os.path.exists(path):
        return _default_state()
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError) as e:
        raise StateError(f"state file {path} unreadable: {e}") from e
    if not isinstance(state, dict):
        raise StateError(f"state file {path} is not a JSON object")
    for k, v in _default_state().items():
        state.setdefault(k, v)
    for k, typ in _FIELD_TYPES.items():
        if not isinstance(state[k], typ):
            raise StateError(f"state file {path}: field {k!r} should be {typ.__name__}")
    lse = state["last_scan_end_ms"]
    if lse is not None and (isinstance(lse, bool) or not isinstance(lse, int)):
        raise StateError(f"state file {path}: last_scan_end_ms should be int or null")
    return state


def save_state(path: str, state: dict) -> None:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, sort_keys=True, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _ensure_trailing_newline(path: str) -> None:
    """檔案存在且最後一個字元不是換行（例如上次寫到一半），先補一個換行，避免新事件黏在壞行後面。"""
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return
    with open(path, "rb+") as f:
        f.seek(-1, os.SEEK_END)
        if f.read(1) != b"\n":
            f.write(b"\n")


def append_events(events: list[dict], events_dir: str) -> None:
    if not events:
        return
    by_month: dict[str, list[dict]] = {}
    for ev in events:
        ts = str(ev["ts_utc"])  # e.g. "2026-12-19T03:15:00Z"
        month = ts[:7]
        if len(month) != 7 or month[4] != "-":
            raise ValueError(f"bad ts_utc in event: {ts!r}")
        by_month.setdefault(month, []).append(ev)
    os.makedirs(events_dir, exist_ok=True)
    for month, evs in sorted(by_month.items()):
        p = os.path.join(events_dir, f"{month}.jsonl")
        _ensure_trailing_newline(p)
        with open(p, "a", encoding="utf-8") as f:
            for ev in evs:
                f.write(json.dumps(ev, ensure_ascii=False, sort_keys=True) + "\n")


# ---------------------------------------------------------------- 事件檔讀寫（回填用）
class EventsError(Exception):
    """事件檔存在但有讀不懂的行。刻意不跳過：跳過後再整檔重寫會把那些行永久刪掉，需人工處理。"""


def load_events(path: str) -> list[dict]:
    """讀取一個 YYYY-MM.jsonl。檔案不存在回傳 []；空白行略過；其餘任何讀不懂的行都拋 EventsError。"""
    if not os.path.exists(path):
        return []
    out: list[dict] = []
    try:
        with open(path, encoding="utf-8") as f:
            for lineno, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except ValueError as e:
                    raise EventsError(f"{path}:{lineno}: invalid JSON: {e}") from e
                if not isinstance(ev, dict):
                    raise EventsError(f"{path}:{lineno}: line is not a JSON object")
                out.append(ev)
    except OSError as e:
        raise EventsError(f"{path}: unreadable: {e}") from e
    except UnicodeDecodeError as e:
        raise EventsError(f"{path}: not valid UTF-8: {e}") from e
    return out


def rewrite_events(path: str, events: list[dict]) -> None:
    """整檔原子性重寫（先寫暫存檔再 os.replace）。保留原本行順序與所有欄位（含未知欄位）；
    key 依字母排序（sort_keys=True），與 append_events 一致，讓 git diff 穩定。"""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".events-", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for ev in events:
                f.write(json.dumps(ev, ensure_ascii=False, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _month_index(ms: int) -> int:
    t = time.gmtime(ms // 1000)
    return t.tm_year * 12 + (t.tm_mon - 1)


def event_files_for_range(events_dir: str, from_ms: int, to_ms: int) -> list[str]:
    """回傳涵蓋 [from_ms, to_ms]（UTC）的月份中，實際存在的 YYYY-MM.jsonl 路徑（由舊到新）。"""
    if from_ms > to_ms:
        return []
    out = []
    for m in range(_month_index(int(from_ms)), _month_index(int(to_ms)) + 1):
        p = os.path.join(events_dir, f"{m // 12:04d}-{m % 12 + 1:02d}.jsonl")
        if os.path.exists(p):
            out.append(p)
    return out
