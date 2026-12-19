"""異常偵測規則（純函式，不做任何 I/O）。

所有門檻都從 cfg（完整解析後的 config.yaml）讀取，程式內不寫死數字。

視窗定義：
- 一個視窗 = window_minutes / bar_minutes 根「連續」的 K 線（預設 15/5 = 3 根）。
- 視窗結束時間 end = 第一根 K 線的 open_time + window_minutes 分鐘。
- 只評估 eval_from_ms < end <= eval_to_ms 的視窗；連續兩次掃描用上一次的
  eval_to_ms 當這一次的 eval_from_ms，每個視窗剛好被評估一次，不重複也不漏。

缺 K 線：MEXC 在某 5 分鐘完全沒成交時可能不回傳那根 K 線。兩根真實 K 線之間的
缺口會補上「無成交」的合成 K 線（成交量 0，開高低收 = 前一根收盤價），讓含有
無成交時段的視窗照樣被評估。第一根之前、最後一根之後不補。R1 基準覆蓋率只計算
真實 K 線（合成 K 線算 0 成交額，但不算「有資料」）。
"""

from __future__ import annotations

from datetime import datetime, timezone

MS_PER_MINUTE = 60_000
MS_PER_HOUR = 3_600_000


def _ms_to_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_event(symbol: str, rule: str, end_ms: int, price: float, change_pct: float,
                quote_vol_15m: float, vol_ratio, quote_vol_24h: float,
                direction: str | None = None) -> dict:
    return {
        "id": f"{symbol}-{rule}-{end_ms}",
        "ts_utc": _ms_to_iso(end_ms),
        "ts_ms": end_ms,
        "symbol": symbol,
        "rule": rule,
        "direction": direction,
        "price": price,
        "change_15m_pct": round(change_pct, 2),
        "quote_vol_15m": round(quote_vol_15m, 2),
        "vol_ratio": None if vol_ratio is None else round(vol_ratio, 2),
        "quote_vol_24h": quote_vol_24h,
        # 以下由第 2 階段回填
        "price_1h": None,
        "price_4h": None,
        "price_24h": None,
        "ret_1h_pct": None,
        "ret_4h_pct": None,
        "ret_24h_pct": None,
    }


def find_triggers(symbol: str, klines: list[dict], eval_from_ms: int, eval_to_ms: int,
                  quote_vol_24h: float, cfg: dict) -> list[dict]:
    """找出 (eval_from_ms, eval_to_ms] 區間內結束的所有視窗中觸發的規則。

    klines：已收盤的 K 線（遞增排序），需包含基準期間（過去 baseline_hours）的資料才能算 R1。
    """
    scan = cfg["scan"]
    rules = cfg["rules"]
    r1 = rules.get("R1", {})
    r2 = rules.get("R2", {})

    bar_ms = int(scan["bar_minutes"]) * MS_PER_MINUTE
    window_ms = int(scan["window_minutes"]) * MS_PER_MINUTE
    n_bars = int(scan["window_minutes"]) // int(scan["bar_minutes"])
    baseline_ms = float(scan["baseline_hours"]) * MS_PER_HOUR
    # 基準期間內「應有」的 K 線數與 15 分鐘段數
    expected_baseline_bars = baseline_ms / bar_ms
    baseline_windows = float(scan["baseline_hours"]) * 60 / float(scan["window_minutes"])

    if n_bars <= 0 or not klines:
        return []

    # 依 open_time 排序並去重
    by_time = {int(k["open_time"]): k for k in klines}
    real_times = sorted(by_time)
    # 補上兩根真實 K 線之間缺漏的「無成交」K 線（只補內部缺口）
    bars: list[dict] = []
    is_real: list[bool] = []
    for idx, t in enumerate(real_times):
        if idx > 0:
            prev_t = real_times[idx - 1]
            prev_close = by_time[prev_t]["close"]
            ft = prev_t + bar_ms
            while ft < t:
                bars.append({"open_time": ft, "open": prev_close, "high": prev_close,
                             "low": prev_close, "close": prev_close, "volume": 0.0,
                             "quote_volume": 0.0, "close_time": ft + bar_ms - 1})
                is_real.append(False)
                ft += bar_ms
        bars.append(by_time[t])
        is_real.append(True)
    times = [int(b["open_time"]) for b in bars]

    triggers: list[dict] = []
    for i in range(len(bars) - n_bars + 1):
        start = times[i]
        end = start + window_ms
        if not (eval_from_ms < end <= eval_to_ms):
            continue
        window = bars[i:i + n_bars]
        # 必須連續、沒有缺漏
        if any(times[i + j + 1] - times[i + j] != bar_ms for j in range(n_bars - 1)):
            continue

        first_open = float(window[0]["open"])
        last_close = float(window[-1]["close"])
        if first_open <= 0:
            continue
        change_pct = (last_close - first_open) / first_open * 100
        qv15 = sum(float(b["quote_volume"]) for b in window)

        # R1 基準：視窗開始前 baseline_hours 內的 K 線（不含視窗本身）
        base_from = start - baseline_ms
        base_idx = [j for j, t in enumerate(times) if base_from <= t < start]
        base_bars = [bars[j] for j in base_idx]
        real_count = sum(1 for j in base_idx if is_real[j])
        vol_ratio = None
        if real_count >= float(r1.get("min_baseline_coverage", 1)) * expected_baseline_bars:
            avg_15m = sum(float(b["quote_volume"]) for b in base_bars) / baseline_windows
            # 基準成交額為 0 時無法算倍數，直接不判斷 R1
            if avg_15m > 0:
                vol_ratio = qv15 / avg_15m

        common = dict(symbol=symbol, end_ms=end, price=last_close, change_pct=change_pct,
                      quote_vol_15m=qv15, vol_ratio=vol_ratio, quote_vol_24h=quote_vol_24h)

        if r1.get("enabled", False) and vol_ratio is not None:
            if vol_ratio >= float(r1["vol_ratio_min"]) and qv15 >= float(r1["quote_vol_15m_min"]):
                triggers.append(_make_event(rule="R1", **common))

        if r2.get("enabled", False):
            if abs(change_pct) >= float(r2["abs_change_pct_min"]):
                direction = "up" if change_pct >= 0 else "down"
                triggers.append(_make_event(rule="R2", direction=direction, **common))

    triggers.sort(key=lambda e: (e["ts_ms"], e["rule"]))
    return triggers


def _cooldown_ms(cfg: dict) -> float:
    return float(cfg["cooldown"]["hours"]) * MS_PER_HOUR


def cooldown_key(ev: dict) -> str:
    """冷卻用的鍵：R1 為 "SYMBOL|R1"；R2 依方向分開，"SYMBOL|R2|up" / "SYMBOL|R2|down"，
    這樣急漲後不久的急跌不會被急漲的冷卻擋掉。"""
    symbol, rule = ev["symbol"], ev["rule"]
    if rule == "R2":
        direction = ev.get("direction")
        if direction not in ("up", "down"):
            chg = ev.get("change_15m_pct") or 0
            direction = "up" if float(chg) >= 0 else "down"
        return f"{symbol}|R2|{direction}"
    return f"{symbol}|{rule}"


def apply_cooldown(triggers: list[dict], cooldowns: dict, cfg: dict) -> tuple[list[dict], dict]:
    """冷卻：同幣同規則距上次觸發未滿 cooldown.hours 就不保留。

    cooldowns：{cooldown_key(事件): 上次觸發 ts_ms}。R2 的急漲、急跌分開冷卻。不修改傳入的 dict，回傳新的。
    只有「被保留（會推播）」的觸發才會更新冷卻時間。
    """
    cd_ms = _cooldown_ms(cfg)
    new_cd = dict(cooldowns)
    kept: list[dict] = []
    for t in sorted(triggers, key=lambda e: (e["ts_ms"], e["rule"])):
        key = cooldown_key(t)
        last = new_cd.get(key)
        if last is not None and t["ts_ms"] - int(last) < cd_ms:
            continue
        kept.append(t)
        new_cd[key] = t["ts_ms"]
    return kept, new_cd


def prune_cooldowns(cooldowns: dict, now_ms: int, cfg: dict) -> dict:
    """移除已超過冷卻時間、不再有作用的紀錄（回傳新 dict）。"""
    cd_ms = _cooldown_ms(cfg)
    return {k: v for k, v in cooldowns.items() if now_ms - int(v) < cd_ms}
