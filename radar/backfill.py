"""回填事件發生後的實際價格（price_1h / price_4h / price_24h 與報酬率）。

做法：
- 只讀最近幾個月的事件檔，找出「目標時間已過、但價格還沒填」的欄位。
- 依幣種分組，每個幣從「最早事件的 ts_ms」抓到「最晚目標時間」（必要時切成多段，每段最多 1000 根），
  取「收盤時間 <= 目標時間、且不早於目標時間 - 容許誤差」的最後一根 K 線收盤價。
- 每個填入的週期另存：price_{h}h_ts（實際採用那根 K 線的收盤時間，ms，取 K 線邊界 open_time + 週期），
  high_{h}h / low_{h}h（事件結束 ts_ms 到該 K 線收盤之間所有 K 線的最高 / 最低價）。
- 只要有抓到這筆事件期間的 K 線，就記錄 last_seen_price / last_seen_ts（最後看到的收盤價與時間），
  讓研究層可以把之後下架的幣當最壞情況處理。
- 找不到合格 K 線或抓取失敗：超過 give_up_hours 就在 backfill_missing 記下週期，
  並在 backfill_reason 記原因（"no_trade" 或 "fetch_error"），之後不再重試；還沒超過就留 null，下次再試。
- 抓取失敗的幣會在事件上記 backfill_last_fail_ms，下次排到沒失敗過的幣後面，避免一直佔住名額。
- 連續 max_consecutive_failures 個幣抓取失敗就停止（熔斷），避免 MEXC 異常時白白耗權重。
- 只用 radar.mexc 既有的公開 klines 端點（權重 1），不新增任何端點。
"""

from __future__ import annotations

import logging
from typing import Callable

from radar import storage
from radar.mexc import KLINE_MAX_LIMIT, MexcBudgetError, MexcRateLimitError

log = logging.getLogger(__name__)

HOUR_MS = 3_600_000
MINUTE_MS = 60_000


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _chunks(start_ms: int, end_ms: int, bar_ms: int, windows: list[tuple[int, int]]):
    """把 [start_ms, end_ms) 切成每段最多 KLINE_MAX_LIMIT 根的請求區間；
    跳過完全不含任何目標視窗的段落，以節省權重。回傳 [(seg_start, seg_end_exclusive, n_bars)]。"""
    out = []
    span = KLINE_MAX_LIMIT * bar_ms
    s = start_ms
    while s < end_ms:
        e = min(s + span, end_ms)
        if any(lo < e and hi > s for lo, hi in windows):
            out.append((s, e, (e - s) // bar_ms))
        s = e
    return out


def _mark_missing(ev: dict, h: int, reason: str) -> None:
    lst = ev.get("backfill_missing")
    if not isinstance(lst, list):
        lst = []
        ev["backfill_missing"] = lst
    if f"{h}h" not in lst:
        lst.append(f"{h}h")
    rs = ev.get("backfill_reason")
    if not isinstance(rs, dict):
        rs = {}
        ev["backfill_reason"] = rs
    rs[f"{h}h"] = reason


def run_backfill(client, cfg: dict, now_ms: int, eval_to_ms: int,
                 should_stop: Callable[[], bool] = lambda: False) -> dict:
    """回填事件後續價格。

    eval_to_ms：最後一根「已完整收盤」的 K 線邊界（由 scan.py 計算）。
    回傳 {"filled", "missing", "pending", "symbols", "errors", "stopped"}。
    stopped：None / "deadline" / "consecutive_failures" / 例外類別名稱。
    """
    b = cfg["backfill"]
    horizons = [int(h) for h in b["horizons_hours"]]
    tol_ms = int(b["tolerance_minutes"]) * MINUTE_MS
    give_up_ms = int(b["give_up_hours"]) * HOUR_MS
    max_symbols = int(b["max_symbols_per_run"])
    max_consec = int(b["max_consecutive_failures"])
    scan_cfg = cfg.get("scan", {})
    interval = scan_cfg.get("kline_interval", "5m")
    bar_ms = int(scan_cfg.get("bar_minutes", 5)) * MINUTE_MS
    events_dir = cfg["paths"]["events_dir"]

    stats = {"filled": 0, "missing": 0, "pending": 0, "symbols": 0, "errors": 0, "stopped": None}
    if not horizons:
        return stats

    # 多留 24 小時緩衝，確保月底的事件一定會被讀到並走到放棄判斷
    from_ms = eval_to_ms - (max(horizons) * HOUR_MS + give_up_ms + 24 * HOUR_MS)
    files = storage.event_files_for_range(events_dir, from_ms, eval_to_ms)
    # 先全部讀完；任何一個檔讀不懂就拋 EventsError，整個回填不做，避免重寫毀掉資料
    loaded: dict[str, list[dict]] = {p: storage.load_events(p) for p in files}

    # due[symbol] = [(path, idx, h, T)]
    due: dict[str, list[tuple[str, int, int, int]]] = {}
    for path, events in loaded.items():
        for idx, ev in enumerate(events):
            sym = ev.get("symbol")
            ts = ev.get("ts_ms")
            if not isinstance(sym, str) or not _is_int(ts):
                log.warning("backfill: skip event without symbol/ts_ms in %s line %d", path, idx + 1)
                continue
            missing = ev.get("backfill_missing")
            missing = missing if isinstance(missing, list) else []
            for h in horizons:
                if ev.get(f"price_{h}h") is not None or f"{h}h" in missing:
                    continue
                T = ts + h * HOUR_MS
                if T > eval_to_ms:
                    continue
                due.setdefault(sym, []).append((path, idx, h, T))

    def last_fail(sym: str) -> int:
        vals = [loaded[p][i].get("backfill_last_fail_ms") for p, i, *_ in due[sym]]
        return max([v for v in vals if _is_int(v)], default=0)

    total_due = sum(len(v) for v in due.values())
    # 沒失敗過的幣優先（最舊到期的先），上次失敗的排後面、失敗越久以前的越前面
    order = sorted(due, key=lambda s: (last_fail(s), min(it[3] for it in due[s]), s))
    if len(order) > max_symbols:
        log.info("backfill: %d symbols due, only %d this run", len(order), max_symbols)
    order = order[:max_symbols]

    changed: set[str] = set()
    consec_fail = 0
    for sym in order:
        items = due[sym]
        ev_ts = {(p, i): loaded[p][i]["ts_ms"] for p, i, *_ in items}
        start = min(min(ev_ts.values()), min(T - tol_ms - bar_ms for *_, T in items))
        max_T = max(it[3] for it in items)
        # 需要的 K 線開盤時間範圍：事件結束 → 目標時間（含容許誤差）
        windows = [(min(ev_ts[(p, i)], T - tol_ms - bar_ms), T) for p, i, _, T in items]
        bars: list[dict] = []
        failed = False
        for seg_start, seg_end, n in _chunks(start, max_T, bar_ms, windows):
            if should_stop():
                stats["stopped"] = "deadline"
                break
            try:
                bars.extend(client.get_klines(sym, interval, seg_start, seg_end - 1, limit=n))
            except (MexcRateLimitError, MexcBudgetError) as e:
                log.warning("backfill: stop (%s: %s)", type(e).__name__, e)
                stats["stopped"] = type(e).__name__
                break
            except Exception as e:  # noqa: BLE001 - 單一幣失敗不影響其他幣
                log.warning("backfill: %s failed: %s: %s", sym, type(e).__name__, e)
                failed = True
                break
        if stats["stopped"]:
            break
        stats["symbols"] += 1

        if failed:
            stats["errors"] += 1
            consec_fail += 1
            for path, idx, h, T in items:
                ev = loaded[path][idx]
                ev["backfill_last_fail_ms"] = int(now_ms)
                changed.add(path)
                if eval_to_ms - T > give_up_ms:
                    _mark_missing(ev, h, "fetch_error")
                    stats["missing"] += 1
            if consec_fail >= max_consec:
                log.warning("backfill: %d consecutive symbol failures, stop", consec_fail)
                stats["stopped"] = "consecutive_failures"
                break
            continue
        consec_fail = 0
        for path, idx, *_ in items:  # 這次抓成功，清掉失敗記號
            if loaded[path][idx].pop("backfill_last_fail_ms", None) is not None:
                changed.add(path)

        # (close_boundary, close, high, low, open_time)，依時間排序、去重
        rows = sorted({k["open_time"]: (k["open_time"] + bar_ms, k["close"], k["high"], k["low"],
                                         k["open_time"]) for k in bars}.values())
        latest_T: dict[tuple[str, int], int] = {}
        for path, idx, h, T in items:
            key = (path, idx)
            latest_T[key] = max(latest_T.get(key, 0), T)
            ev = loaded[path][idx]
            ts = ev_ts[key]
            pick = None
            for row in rows:
                if row[0] > T:
                    break
                if row[0] >= T - tol_ms:
                    pick = row
            if pick is not None:
                close_ts, close = pick[0], pick[1]
                path_rows = [r for r in rows if r[4] >= ts and r[0] <= close_ts] or [pick]
                ev[f"price_{h}h"] = close
                ev[f"price_{h}h_ts"] = close_ts
                ev[f"high_{h}h"] = max(r[2] for r in path_rows)
                ev[f"low_{h}h"] = min(r[3] for r in path_rows)
                base = ev.get("price")
                ev[f"ret_{h}h_pct"] = (round((close / base - 1) * 100, 2)
                                       if _is_num(base) and base > 0 else None)
                stats["filled"] += 1
                changed.add(path)
            elif eval_to_ms - T > give_up_ms:
                _mark_missing(ev, h, "no_trade")
                stats["missing"] += 1
                changed.add(path)

        # 最後看到的價格（研究層把下架的幣當最壞情況用）
        for (path, idx), lt in latest_T.items():
            ev = loaded[path][idx]
            seen = [r for r in rows if r[4] >= ev_ts[(path, idx)] and r[0] <= lt]
            if not seen:
                continue
            r = seen[-1]
            old = ev.get("last_seen_ts")
            if not _is_int(old) or r[0] > old:
                ev["last_seen_price"] = r[1]
                ev["last_seen_ts"] = r[0]
                changed.add(path)

    for path in files:
        if path in changed:
            storage.rewrite_events(path, loaded[path])
    stats["pending"] = total_due - stats["filled"] - stats["missing"]
    log.info("backfill: %s", stats)
    return stats
