"""狀態檔與事件紀錄的讀寫。"""

from __future__ import annotations

import json
import logging
import os
import tempfile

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
        with open(p, "a", encoding="utf-8") as f:
            for ev in evs:
                f.write(json.dumps(ev, ensure_ascii=False, sort_keys=True) + "\n")
