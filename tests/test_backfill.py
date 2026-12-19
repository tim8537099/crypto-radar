import calendar
import json
import os

import pytest

from radar import storage
from radar.backfill import run_backfill
from radar.mexc import MexcBudgetError, MexcError, MexcRateLimitError
from radar.storage import EventsError, event_files_for_range, load_events, rewrite_events

H = 3_600_000
M = 60_000
BAR = 5 * M


def ms(y, mo, d, h=0, mi=0):
    return calendar.timegm((y, mo, d, h, mi, 0)) * 1000


def iso(t):
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t // 1000))


@pytest.fixture
def cfg(tmp_path):
    return {
        "backfill": {"horizons_hours": [1, 4, 24], "tolerance_minutes": 30,
                     "give_up_hours": 48, "max_symbols_per_run": 200,
                     "max_consecutive_failures": 5},
        "scan": {"kline_interval": "5m", "bar_minutes": 5},
        "paths": {"events_dir": str(tmp_path / "events")},
    }


def make_event(symbol, ts, price=100.0, **extra):
    ev = {"change_15m_pct": 1.0, "direction": None, "id": f"{symbol}-R1-{ts}", "notified": True,
          "price": price, "price_1h": None, "price_24h": None, "price_4h": None,
          "quote_vol_15m": 1.0, "quote_vol_24h": 1.0, "ret_1h_pct": None, "ret_24h_pct": None,
          "ret_4h_pct": None, "rule": "R1", "symbol": symbol, "ts_ms": ts, "ts_utc": iso(ts),
          "vol_ratio": 1.0}
    ev.update(extra)
    return ev


def write_events(cfg, events):
    d = cfg["paths"]["events_dir"]
    os.makedirs(d, exist_ok=True)
    by = {}
    for ev in events:
        by.setdefault(ev["ts_utc"][:7], []).append(ev)
    for month, evs in by.items():
        with open(os.path.join(d, f"{month}.jsonl"), "w", encoding="utf-8") as f:
            for ev in evs:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")


def read_all(cfg):
    d = cfg["paths"]["events_dir"]
    out = []
    for name in sorted(os.listdir(d)):
        out += load_events(os.path.join(d, name))
    return out


class FakeClient:
    """price_fn(close_time) -> close；gaps: set of open_times with no bar."""

    def __init__(self, price_fn=lambda ct: ct / H, gaps=(), fail=None):
        self.price_fn = price_fn
        self.gaps = set(gaps)
        self.fail = fail or {}
        self.calls = []

    def get_klines(self, symbol, interval, start_ms, end_ms, limit=1000):
        self.calls.append((symbol, interval, start_ms, end_ms, limit))
        if symbol in self.fail:
            raise self.fail[symbol]
        assert interval == "5m"
        assert limit <= 1000
        out = []
        t = (start_ms + BAR - 1) // BAR * BAR
        while t <= end_ms and len(out) < limit:
            if t not in self.gaps:
                c = float(self.price_fn(t + BAR))
                out.append({"open_time": t, "close": c, "high": c + 1, "low": c - 1,
                            "close_time": t + BAR - 1})
            t += BAR
        return out


T0 = ms(2026, 12, 10, 12, 0)


def test_fills_1h_when_due_leaves_4h_24h(cfg):
    write_events(cfg, [make_event("AUSDT", T0, price=50.0)])
    c = FakeClient(price_fn=lambda ct: 55.0 if ct == T0 + H else 1.0)
    st = run_backfill(c, cfg, T0 + 2 * H, T0 + 2 * H)
    ev = read_all(cfg)[0]
    assert ev["price_1h"] == 55.0 and ev["ret_1h_pct"] == 10.0
    assert ev["price_4h"] is None and ev["price_24h"] is None
    assert ev["price_1h_ts"] == T0 + H
    assert ev["high_1h"] == 56.0 and ev["low_1h"] == 0.0  # 路徑上其他 K 線 close=1 → low=0
    assert ev["last_seen_price"] == 55.0 and ev["last_seen_ts"] == T0 + H
    assert st == {"filled": 1, "missing": 0, "pending": 0, "symbols": 1, "errors": 0,
                  "stopped": None}
    assert len(c.calls) == 1
    _, _, start, end, limit = c.calls[0]
    assert start == T0 and end == T0 + H - 1 and limit == 12  # 從事件 ts_ms 開始抓


def test_not_due_untouched(cfg):
    write_events(cfg, [make_event("AUSDT", T0)])
    p = os.path.join(cfg["paths"]["events_dir"], "2026-12.jsonl")
    before = open(p, encoding="utf-8").read()
    c = FakeClient()
    st = run_backfill(c, cfg, T0 + H - BAR, T0 + H - BAR)
    assert c.calls == [] and st["filled"] == 0 and st["symbols"] == 0
    assert open(p, encoding="utf-8").read() == before


def test_tolerance_falls_back_to_earlier_bar(cfg):
    write_events(cfg, [make_event("AUSDT", T0, price=100.0)])
    target = T0 + H
    # 目標 K 線與前一根缺資料 → 取再前一根（收盤 = target - 10 分）
    c = FakeClient(price_fn=lambda ct: ct, gaps={target - BAR, target - 2 * BAR})
    run_backfill(c, cfg, T0 + 2 * H, T0 + 2 * H)
    assert read_all(cfg)[0]["price_1h"] == float(target - 10 * M)


def test_no_bar_within_tolerance_stays_pending_then_gives_up(cfg):
    write_events(cfg, [make_event("AUSDT", T0)])
    target = T0 + H
    gaps = {target - k * BAR for k in range(1, 8)}  # 容許範圍內全部缺
    c = FakeClient(gaps=gaps)
    st = run_backfill(c, cfg, T0 + 2 * H, T0 + 2 * H)
    assert st["pending"] == 1 and read_all(cfg)[0].get("backfill_missing") is None
    # 超過 give_up_hours（48h）
    now = T0 + 24 * H + 49 * H  # 三個目標都已超過 48h
    c = FakeClient(gaps=gaps | {T0 + 4 * H - k * BAR for k in range(1, 8)}
                   | {T0 + 24 * H - k * BAR for k in range(1, 8)})
    st = run_backfill(c, cfg, now, now)
    ev = read_all(cfg)[0]
    assert ev["backfill_missing"] == ["1h", "4h", "24h"]
    assert ev["backfill_reason"] == {"1h": "no_trade", "4h": "no_trade", "24h": "no_trade"}
    assert ev["last_seen_ts"] == T0 + 24 * H - 7 * BAR  # 缺口前最後一根的收盤時間
    assert st["missing"] == 3
    c2 = FakeClient()
    st = run_backfill(c2, cfg, now + H, now + H)
    assert c2.calls == [] and st["pending"] == 0


def test_month_boundary(cfg):
    ts = ms(2026, 11, 30, 23, 0)
    write_events(cfg, [make_event("AUSDT", ts)])
    now = ms(2026, 12, 2, 0, 0)
    write_events(cfg, [make_event("BUSDT", now - 10 * H)])  # 讓 12 月檔也存在
    run_backfill(FakeClient(), cfg, now, now)
    nov = load_events(os.path.join(cfg["paths"]["events_dir"], "2026-11.jsonl"))[0]
    assert nov["price_24h"] == float((ts + 24 * H) / H)
    assert nov["price_1h"] is not None and nov["price_4h"] is not None


def test_already_filled_not_requested(cfg):
    write_events(cfg, [make_event("AUSDT", T0, price_1h=1.0, ret_1h_pct=0.0)])
    c = FakeClient()
    st = run_backfill(c, cfg, T0 + 2 * H, T0 + 2 * H)
    assert c.calls == [] and st["filled"] == 0


@pytest.mark.parametrize("exc", [MexcRateLimitError("429"), MexcBudgetError("budget")])
def test_rate_limit_or_budget_stops(cfg, exc):
    write_events(cfg, [make_event("AUSDT", T0), make_event("BUSDT", T0 + M)])
    c = FakeClient(fail={"AUSDT": exc})
    st = run_backfill(c, cfg, T0 + 2 * H, T0 + 2 * H)
    assert st["stopped"] == type(exc).__name__
    assert [x[0] for x in c.calls] == ["AUSDT"]
    assert st["pending"] == 2


def test_other_exception_continues(cfg):
    write_events(cfg, [make_event("AUSDT", T0), make_event("BUSDT", T0 + 5 * M)])
    c = FakeClient(fail={"AUSDT": MexcError("boom")})
    st = run_backfill(c, cfg, T0 + 2 * H, T0 + 2 * H)
    evs = read_all(cfg)
    assert evs[0]["price_1h"] is None and evs[1]["price_1h"] is not None
    assert st == {"filled": 1, "missing": 0, "pending": 1, "symbols": 2, "errors": 1,
                  "stopped": None}
    assert evs[0]["backfill_last_fail_ms"] == T0 + 2 * H and "backfill_missing" not in evs[0]


def test_should_stop(cfg):
    write_events(cfg, [make_event("AUSDT", T0)])
    c = FakeClient()
    st = run_backfill(c, cfg, T0 + 2 * H, T0 + 2 * H, should_stop=lambda: True)
    assert c.calls == [] and st["stopped"] == "deadline"


def test_unknown_keys_and_order_preserved(cfg):
    evs = [make_event("BUSDT", T0, zz_custom={"a": "中文"}),
           make_event("AUSDT", T0 + 5 * M, zz_custom=1),
           make_event("CUSDT", T0 + 3 * H)]  # 未到期
    write_events(cfg, evs)
    run_backfill(FakeClient(), cfg, T0 + 2 * H, T0 + 2 * H)
    p = os.path.join(cfg["paths"]["events_dir"], "2026-12.jsonl")
    text = open(p, encoding="utf-8").read()
    assert "中文" in text
    out = load_events(p)
    assert [e["symbol"] for e in out] == ["BUSDT", "AUSDT", "CUSDT"]
    assert out[0]["zz_custom"] == {"a": "中文"} and out[1]["zz_custom"] == 1
    assert list(out[0].keys()) == sorted(out[0].keys())
    assert out[2] == evs[2]


def test_malformed_line_raises_and_file_untouched(cfg):
    write_events(cfg, [make_event("AUSDT", T0)])
    p = os.path.join(cfg["paths"]["events_dir"], "2026-12.jsonl")
    with open(p, "a", encoding="utf-8") as f:
        f.write("{broken\n")
    before = open(p, encoding="utf-8").read()
    c = FakeClient()
    with pytest.raises(EventsError):
        run_backfill(c, cfg, T0 + 2 * H, T0 + 2 * H)
    assert c.calls == []
    assert open(p, encoding="utf-8").read() == before


def test_max_symbols_per_run(cfg):
    cfg["backfill"]["max_symbols_per_run"] = 2
    write_events(cfg, [make_event("CUSDT", T0 + 10 * M), make_event("AUSDT", T0),
                       make_event("BUSDT", T0 + 5 * M)])
    c = FakeClient()
    st = run_backfill(c, cfg, T0 + 2 * H, T0 + 2 * H)
    assert [x[0] for x in c.calls] == ["AUSDT", "BUSDT"]  # 最舊的先
    assert st["symbols"] == 2 and st["pending"] == 1


def test_one_request_per_symbol_multiple_horizons(cfg):
    write_events(cfg, [make_event("AUSDT", T0), make_event("AUSDT", T0 + H)])
    c = FakeClient()
    st = run_backfill(c, cfg, T0 + 5 * H, T0 + 5 * H)
    assert len(c.calls) == 1
    assert st["filled"] == 4  # 兩筆的 1h，加上第一筆的 4h、第二筆的 4h
    evs = read_all(cfg)
    assert evs[0]["price_4h"] == float(T0 / H + 4)


def test_large_span_split_and_skips_empty_segments(cfg):
    # 同幣兩筆事件相距 ~96h（> 1000 根 5m），中間沒有目標 → 只請求有目標的段落
    old = T0
    new = T0 + 96 * H
    write_events(cfg, [make_event("AUSDT", old), make_event("AUSDT", new)])
    c = FakeClient()
    now = new + 2 * H
    st = run_backfill(c, cfg, now, now)
    assert all(x[4] <= 1000 for x in c.calls)
    assert st["filled"] == 4  # old 的 1h/4h/24h + new 的 1h
    assert len(c.calls) == 2


def test_zero_price_ret_none(cfg):
    write_events(cfg, [make_event("AUSDT", T0, price=0)])
    run_backfill(FakeClient(), cfg, T0 + 2 * H, T0 + 2 * H)
    ev = read_all(cfg)[0]
    assert ev["price_1h"] is not None and ev["ret_1h_pct"] is None


def test_high_low_path_and_ts(cfg):
    write_events(cfg, [make_event("AUSDT", T0, price=100.0)])
    spike = T0 + 20 * M  # 收盤時間
    c = FakeClient(price_fn=lambda ct: 200.0 if ct == spike else (50.0 if ct == T0 + 2 * H else 100.0))
    run_backfill(c, cfg, T0 + 5 * H, T0 + 5 * H)
    ev = read_all(cfg)[0]
    assert ev["high_1h"] == 201.0 and ev["low_1h"] == 99.0
    assert ev["high_4h"] == 201.0 and ev["low_4h"] == 49.0
    assert ev["price_4h_ts"] == T0 + 4 * H
    # 事件開始前的 K 線不算入路徑
    assert all(x[2] >= T0 for x in c.calls)


def test_circuit_breaker(cfg):
    cfg["backfill"]["max_consecutive_failures"] = 3
    syms = [f"S{i}USDT" for i in range(6)]
    write_events(cfg, [make_event(s, T0 + i * BAR) for i, s in enumerate(syms)])
    c = FakeClient(fail={s: MexcError("boom") for s in syms[:4]})
    st = run_backfill(c, cfg, T0 + 2 * H, T0 + 2 * H)
    assert st["stopped"] == "consecutive_failures"
    assert [x[0] for x in c.calls] == syms[:3]
    assert st["errors"] == 3 and st["pending"] == 6


def test_circuit_breaker_resets_on_success(cfg):
    cfg["backfill"]["max_consecutive_failures"] = 2
    syms = ["AUSDT", "BUSDT", "CUSDT", "DUSDT"]
    write_events(cfg, [make_event(s, T0 + i * BAR) for i, s in enumerate(syms)])
    c = FakeClient(fail={"AUSDT": MexcError("x"), "CUSDT": MexcError("x")})
    st = run_backfill(c, cfg, T0 + 2 * H, T0 + 2 * H)
    assert st["stopped"] is None and st["filled"] == 2 and st["errors"] == 2


def test_fetch_error_past_give_up_marked_missing(cfg):
    write_events(cfg, [make_event("AUSDT", T0)])
    now = T0 + 1 * H + 49 * H  # 1h 已超過 48h，4h 與 24h 還沒
    c = FakeClient(fail={"AUSDT": MexcError("delisted")})
    st = run_backfill(c, cfg, now, now)
    ev = read_all(cfg)[0]
    assert ev["backfill_missing"] == ["1h"]
    assert ev["backfill_reason"] == {"1h": "fetch_error"}
    assert st["missing"] == 1 and st["pending"] == 2


def test_failed_symbols_ordered_after_fresh(cfg):
    cfg["backfill"]["max_symbols_per_run"] = 1
    write_events(cfg, [make_event("AUSDT", T0), make_event("BUSDT", T0 + 5 * M)])
    c = FakeClient(fail={"AUSDT": MexcError("x")})
    run_backfill(c, cfg, T0 + 2 * H, T0 + 2 * H)
    assert [x[0] for x in c.calls] == ["AUSDT"]
    c2 = FakeClient()
    run_backfill(c2, cfg, T0 + 3 * H, T0 + 3 * H)
    assert [x[0] for x in c2.calls] == ["BUSDT"]  # 上次失敗的 A 讓位
    c3 = FakeClient()
    run_backfill(c3, cfg, T0 + 4 * H, T0 + 4 * H)
    assert [x[0] for x in c3.calls] == ["AUSDT"]
    assert "backfill_last_fail_ms" not in read_all(cfg)[0]  # 成功後清掉


def test_month_end_event_reaches_give_up(cfg):
    ts = ms(2026, 11, 30, 23, 0)
    write_events(cfg, [make_event("AUSDT", ts)])
    # 24h 目標 = 12/1 23:00；48h 後 = 12/3 23:00；再過一點點才檢查
    now = ts + 24 * H + 48 * H + 2 * H
    c = FakeClient(fail={"AUSDT": MexcError("gone")})
    run_backfill(c, cfg, now, now)
    nov = load_events(os.path.join(cfg["paths"]["events_dir"], "2026-11.jsonl"))[0]
    assert nov["backfill_missing"] == ["1h", "4h", "24h"]


def test_last_seen_not_overwritten_by_older(cfg):
    write_events(cfg, [make_event("AUSDT", T0, last_seen_ts=T0 + 10 * H, last_seen_price=9.0)])
    run_backfill(FakeClient(), cfg, T0 + 2 * H, T0 + 2 * H)
    ev = read_all(cfg)[0]
    assert ev["last_seen_ts"] == T0 + 10 * H and ev["last_seen_price"] == 9.0


# ------------------------------------------------------------------ storage helpers
def test_load_events_missing_and_blank_lines(tmp_path):
    assert load_events(str(tmp_path / "x.jsonl")) == []
    p = tmp_path / "e.jsonl"
    p.write_text('{"a": 1}\n\n{"b": 2}\n', encoding="utf-8")
    assert load_events(str(p)) == [{"a": 1}, {"b": 2}]


@pytest.mark.parametrize("bad", ["{x\n", "[1]\n", "3\n"])
def test_load_events_malformed(tmp_path, bad):
    p = tmp_path / "e.jsonl"
    p.write_text('{"a": 1}\n' + bad, encoding="utf-8")
    with pytest.raises(EventsError):
        load_events(str(p))


def test_rewrite_events_atomic_roundtrip(tmp_path):
    p = tmp_path / "d" / "e.jsonl"
    evs = [{"z": 1, "a": "中文"}, {"b": None}]
    rewrite_events(str(p), evs)
    assert p.read_text(encoding="utf-8") == '{"a": "中文", "z": 1}\n{"b": null}\n'
    assert load_events(str(p)) == evs
    assert [f for f in os.listdir(p.parent) if f.endswith(".tmp")] == []


def test_rewrite_events_failure_keeps_original(tmp_path, monkeypatch):
    p = tmp_path / "e.jsonl"
    p.write_text('{"a": 1}\n', encoding="utf-8")

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(storage.os, "replace", boom)
    with pytest.raises(OSError):
        rewrite_events(str(p), [{"b": 2}])
    assert p.read_text(encoding="utf-8") == '{"a": 1}\n'
    assert [f for f in os.listdir(tmp_path) if f.endswith(".tmp")] == []


def test_event_files_for_range(tmp_path):
    for m in ["2026-10", "2026-11", "2027-01"]:
        (tmp_path / f"{m}.jsonl").write_text("", encoding="utf-8")
    got = event_files_for_range(str(tmp_path), ms(2026, 11, 15), ms(2027, 1, 1, 0, 5))
    assert [os.path.basename(x) for x in got] == ["2026-11.jsonl", "2027-01.jsonl"]
    assert event_files_for_range(str(tmp_path), ms(2027, 2, 1), ms(2027, 1, 1)) == []
