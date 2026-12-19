import copy
from pathlib import Path

import pytest
import yaml

from radar.rules import apply_cooldown, cooldown_key, find_triggers, prune_cooldowns

ROOT = Path(__file__).resolve().parents[1]
CFG = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))

BAR = CFG["scan"]["bar_minutes"] * 60_000
WIN = CFG["scan"]["window_minutes"] * 60_000
N_WIN_BARS = CFG["scan"]["window_minutes"] // CFG["scan"]["bar_minutes"]
BASE_BARS = int(CFG["scan"]["baseline_hours"] * 60 / CFG["scan"]["bar_minutes"])
HOUR = 3_600_000
T0 = 1_766_000_000_000 - (1_766_000_000_000 % BAR)  # 對齊 5 分鐘


def bar(t, o=1.0, c=1.0, qv=1000.0):
    return {"open_time": t, "open": o, "high": max(o, c), "low": min(o, c), "close": c,
            "volume": qv / max(c, 1e-9), "close_time": t + BAR - 1, "quote_volume": qv}


def make_series(window_bars, base_qv=1000.0, base_count=BASE_BARS):
    """前面 base_count 根平穩基準 K 線，接著 window_bars（list of (o, c, qv)）。
    回傳 (klines, 最後一個視窗的結束時間)。"""
    ks = []
    t = T0
    for _ in range(base_count):
        ks.append(bar(t, qv=base_qv))
        t += BAR
    for o, c, qv in window_bars:
        ks.append(bar(t, o, c, qv))
        t += BAR
    return ks, t  # t = 最後一根的 open_time + BAR = 最後視窗結束時間


def rules_of(trs):
    return sorted(t["rule"] for t in trs)


# 基準：每根 1000 → 24h 共 288000，平均每 15 分鐘 3000
HOT = [(1.0, 1.0, 10000.0)] * 3  # 15 分鐘 30000 → 10 倍


def only_last_window(ks, end):
    return find_triggers("ABCUSDT", ks, end - BAR, end, 500000.0, CFG)


# ---------- R1 ----------

def test_r1_triggers():
    ks, end = make_series(HOT)
    trs = only_last_window(ks, end)
    assert rules_of(trs) == ["R1"]
    ev = trs[0]
    assert ev["vol_ratio"] == 10.0
    assert ev["quote_vol_15m"] == 30000.0
    assert ev["ts_ms"] == end
    assert ev["id"] == f"ABCUSDT-R1-{end}"
    assert ev["ts_utc"].endswith("Z")
    assert ev["direction"] is None
    for k in ("price_1h", "price_4h", "price_24h", "ret_1h_pct", "ret_4h_pct", "ret_24h_pct"):
        assert ev[k] is None


def test_r1_ratio_below_threshold():
    # 15 分鐘 12000 / 3000 = 4 倍 < 5；成交額門檻用較低基準確保只差在倍數
    cfg = copy.deepcopy(CFG)
    cfg["rules"]["R1"]["quote_vol_15m_min"] = 1
    ks, end = make_series([(1.0, 1.0, 4000.0)] * 3)
    assert find_triggers("ABCUSDT", ks, end - BAR, end, 1e6, cfg) == []


def test_r1_volume_below_min():
    # 基準每根 10 → 平均 30；15 分鐘 3000 → 100 倍，但 3000 < 20000
    ks, end = make_series([(1.0, 1.0, 1000.0)] * 3, base_qv=10.0)
    assert only_last_window(ks, end) == []


def test_r1_insufficient_baseline_new_listing():
    # 只有 50% 的基準 K 線（新上架），不判斷 R1
    ks, end = make_series(HOT, base_count=BASE_BARS // 2)
    assert only_last_window(ks, end) == []


def test_r1_zero_baseline_skipped():
    ks, end = make_series(HOT, base_qv=0.0)
    assert only_last_window(ks, end) == []


def test_r1_disabled():
    cfg = copy.deepcopy(CFG)
    cfg["rules"]["R1"]["enabled"] = False
    ks, end = make_series(HOT)
    assert find_triggers("ABCUSDT", ks, end - BAR, end, 1e6, cfg) == []


# ---------- R2 ----------

def test_r2_up():
    ks, end = make_series([(1.0, 1.03, 1000.0), (1.03, 1.06, 1000.0), (1.06, 1.09, 1000.0)])
    trs = only_last_window(ks, end)
    assert rules_of(trs) == ["R2"]
    assert trs[0]["change_15m_pct"] == 9.0
    assert trs[0]["price"] == 1.09
    assert trs[0]["direction"] == "up"


def test_r2_down():
    ks, end = make_series([(1.0, 0.97, 1000.0), (0.97, 0.94, 1000.0), (0.94, 0.91, 1000.0)])
    trs = only_last_window(ks, end)
    assert rules_of(trs) == ["R2"]
    assert trs[0]["change_15m_pct"] == -9.0
    assert trs[0]["direction"] == "down"


def test_r2_below_threshold():
    ks, end = make_series([(1.0, 1.02, 1000.0), (1.02, 1.04, 1000.0), (1.04, 1.07, 1000.0)])
    assert only_last_window(ks, end) == []
    ks, end = make_series([(1.0, 0.98, 1000.0), (0.98, 0.95, 1000.0), (0.95, 0.93, 1000.0)])
    assert only_last_window(ks, end) == []


def test_r1_and_r2_both():
    ks, end = make_series([(1.0, 1.05, 10000.0), (1.05, 1.08, 10000.0), (1.08, 1.10, 10000.0)])
    assert rules_of(only_last_window(ks, end)) == ["R1", "R2"]


# ---------- 視窗邊界 ----------

def test_window_boundaries_each_window_once():
    # 熱量 3 根在最後，只有「結束時間 = end」的那個視窗含全部 3 根爆量 K 線；
    # 用 R2 觀察：最後一根暴漲 20%，所有包含它的視窗（僅最後一個）觸發
    ks, end = make_series([(1.0, 1.0, 1000.0)] * 6 + [(1.0, 1.2, 1000.0)])
    # eval_to 不含最後視窗 → 不觸發
    assert find_triggers("X", ks, end - 2 * BAR, end - BAR, 1e6, CFG) == []
    # eval_to 剛好 = end（含）→ 觸發
    assert rules_of(find_triggers("X", ks, end - BAR, end, 1e6, CFG)) == ["R2"]
    # eval_from 剛好 = end（不含）→ 不觸發
    assert find_triggers("X", ks, end, end + BAR, 1e6, CFG) == []


def test_consecutive_scans_cover_each_window_exactly_once():
    # 每根都漲 5%，每個 3 根視窗都約 +15.76%，觸發 R2
    rows = []
    p = 1.0
    for _ in range(12):
        rows.append((p, p * 1.05, 1000.0))
        p *= 1.05
    ks, end = make_series(rows)
    full = find_triggers("X", ks, end - 10 * BAR, end, 1e6, CFG)
    mid = end - 4 * BAR
    a = find_triggers("X", ks, end - 10 * BAR, mid, 1e6, CFG)
    b = find_triggers("X", ks, mid, end, 1e6, CFG)
    assert len(full) == 10
    assert [t["id"] for t in a + b] == [t["id"] for t in full]
    assert len({t["id"] for t in a + b}) == 10


# ---------- 缺 K 線（無成交時段）----------

def test_internal_gap_filled_r2_still_triggers():
    # 中間那根沒成交（MEXC 沒回傳），補成「收盤價不變、成交量 0」的 K 線後，視窗照樣評估：
    # 1.0 開 → 1.05 → (無成交，維持 1.05) → 1.10，漲幅 10% ≥ 8%
    ks, end = make_series([(1.0, 1.05, 1000.0), (1.05, 1.08, 1000.0), (1.05, 1.10, 1000.0)])
    del ks[-2]
    trs = find_triggers("X", ks, end - BAR, end, 1e6, CFG)
    assert rules_of(trs) == ["R2"]
    assert trs[0]["change_15m_pct"] == 10.0
    assert trs[0]["quote_vol_15m"] == 2000.0  # 缺的那根算 0


def test_internal_gap_filled_r1_still_triggers():
    # 視窗中間缺一根：15 分鐘 = 15000 + 0 + 15000 = 30000，基準平均 3000 → 10 倍
    ks, end = make_series([(1.0, 1.0, 15000.0)] * 3)
    del ks[-2]
    trs = find_triggers("X", ks, end - BAR, end, 1e6, CFG)
    assert rules_of(trs) == ["R1"]
    assert trs[0]["vol_ratio"] == 10.0


def test_internal_gap_filled_below_threshold_not_triggered():
    # 補了缺口但數值沒過門檻，仍不該觸發
    ks, end = make_series([(1.0, 1.02, 1000.0), (1.02, 1.03, 1000.0), (1.02, 1.04, 1000.0)])
    del ks[-2]
    assert find_triggers("X", ks, end - BAR, end, 1e6, CFG) == []


def test_no_bars_invented_after_last_real_bar():
    # 最後一根之後不補：最後一根被刪掉時，結束於 end 的視窗不存在、不評估
    ks, end = make_series([(1.0, 1.05, 1000.0), (1.05, 1.10, 1000.0), (1.10, 1.20, 1000.0)])
    del ks[-1]
    assert find_triggers("X", ks, end - BAR, end, 1e6, CFG) == []


def test_no_bars_invented_before_first_real_bar():
    # 只有 2 根真實 K 線，第一根之前不補，湊不成 3 根視窗
    ks = [bar(T0, 1.0, 1.1), bar(T0 + BAR, 1.1, 1.3)]
    assert find_triggers("X", ks, T0 - 10 * BAR, T0 + 10 * BAR, 1e6, CFG) == []


def test_filled_bars_do_not_count_as_baseline_coverage():
    # 基準期間只有一半是真實 K 線（另一半是內部缺口被補的），覆蓋率不足 → 不判斷 R1
    ks, end = make_series(HOT)
    base = ks[:BASE_BARS]
    kept_base = [b for i, b in enumerate(base) if i % 2 == 0 or i == BASE_BARS - 1]
    ks2 = kept_base + ks[BASE_BARS:]
    assert only_last_window(ks2, end) == []
    # 對照：缺少不多（覆蓋率仍 >= 門檻）時 R1 照常判斷
    drop = int(BASE_BARS * (1 - CFG["rules"]["R1"]["min_baseline_coverage"])) - 1
    ks3 = [b for i, b in enumerate(base) if not (1 <= i <= drop)] + ks[BASE_BARS:]
    assert rules_of(only_last_window(ks3, end)) == ["R1"]


def test_sorted_by_ts():
    rows = [(1.0, 1.1, 1000.0)] * 5
    ks, end = make_series(rows)
    trs = find_triggers("X", ks, end - 5 * BAR, end, 1e6, CFG)
    assert [t["ts_ms"] for t in trs] == sorted(t["ts_ms"] for t in trs)


# ---------- 冷卻 ----------

def ev(sym, rule, ts, direction=None):
    if rule == "R2" and direction is None:
        direction = "up"
    return {"symbol": sym, "rule": rule, "ts_ms": ts, "id": f"{sym}-{rule}-{ts}",
            "direction": direction}


def test_cooldown_suppresses_within_window_and_allows_after():
    cd_ms = CFG["cooldown"]["hours"] * HOUR
    prev = {"ABCUSDT|R1": T0}
    kept, new = apply_cooldown([ev("ABCUSDT", "R1", T0 + cd_ms - BAR)], prev, CFG)
    assert kept == []
    assert new == prev
    kept, new = apply_cooldown([ev("ABCUSDT", "R1", T0 + cd_ms)], prev, CFG)
    assert len(kept) == 1
    assert new["ABCUSDT|R1"] == T0 + cd_ms
    assert prev == {"ABCUSDT|R1": T0}  # 不修改輸入


def test_cooldown_rules_and_symbols_independent():
    prev = {"ABCUSDT|R1": T0}
    trs = [ev("ABCUSDT", "R1", T0 + BAR), ev("ABCUSDT", "R2", T0 + BAR), ev("XYZUSDT", "R1", T0 + BAR)]
    kept, new = apply_cooldown(trs, prev, CFG)
    assert sorted((k["symbol"], k["rule"]) for k in kept) == [("ABCUSDT", "R2"), ("XYZUSDT", "R1")]
    assert new["ABCUSDT|R1"] == T0


def test_cooldown_multiple_windows_same_scan():
    cd_ms = CFG["cooldown"]["hours"] * HOUR
    trs = [ev("A", "R2", T0 + i * BAR) for i in range(5)] + [ev("A", "R2", T0 + cd_ms)]
    kept, new = apply_cooldown(list(reversed(trs)), {}, CFG)
    assert [k["ts_ms"] for k in kept] == [T0, T0 + cd_ms]
    assert new == {"A|R2|up": T0 + cd_ms}


def test_cooldown_key_format():
    assert cooldown_key(ev("A", "R1", T0)) == "A|R1"
    assert cooldown_key(ev("A", "R2", T0, "up")) == "A|R2|up"
    assert cooldown_key(ev("A", "R2", T0, "down")) == "A|R2|down"


def test_cooldown_r2_up_and_down_independent():
    # 急漲後不久急跌：急跌不被急漲的冷卻擋掉；但同方向仍被擋
    prev = {"A|R2|up": T0}
    trs = [ev("A", "R2", T0 + 2 * BAR, "down"), ev("A", "R2", T0 + 3 * BAR, "up")]
    kept, new = apply_cooldown(trs, prev, CFG)
    assert [(k["direction"], k["ts_ms"]) for k in kept] == [("down", T0 + 2 * BAR)]
    assert new == {"A|R2|up": T0, "A|R2|down": T0 + 2 * BAR}
    assert all(k["rule"] == "R2" for k in kept)


def test_cooldown_r2_end_to_end_pump_then_crash():
    # 從 K 線直接跑：先急漲觸發，接著急跌也觸發
    rows = [(1.0, 1.04, 1000.0), (1.04, 1.08, 1000.0), (1.08, 1.12, 1000.0),
            (1.12, 1.12, 1000.0), (1.12, 1.0, 1000.0), (1.0, 0.95, 1000.0)]
    ks, end = make_series(rows)
    trs = find_triggers("A", ks, end - 4 * BAR, end, 1e6, CFG)
    kept, _ = apply_cooldown(trs, {}, CFG)
    dirs = [k["direction"] for k in kept if k["rule"] == "R2"]
    assert dirs == ["up", "down"]


def test_prune_cooldowns():
    cd_ms = CFG["cooldown"]["hours"] * HOUR
    cds = {"A|R1": T0, "B|R1": T0 + cd_ms}
    assert prune_cooldowns(cds, T0 + cd_ms, CFG) == {"B|R1": T0 + cd_ms}
    assert cds == {"A|R1": T0, "B|R1": T0 + cd_ms}
