"""scan.py 整合測試：用假的 MEXC 客戶端跑完整流程（不連網路）。"""

import copy
import json
import os

import pytest
import yaml

from radar import scan
from radar.mexc import MexcError, MexcRateLimitError

MIN = 60_000
BAR = 5 * MIN
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def cfg(tmp_path):
    with open(os.path.join(ROOT, "config.yaml"), encoding="utf-8") as f:
        c = yaml.safe_load(f)
    c = copy.deepcopy(c)
    c["paths"]["events_dir"] = str(tmp_path / "events")
    c["paths"]["state_file"] = str(tmp_path / "state.json")
    return c


class FakeClient:
    """每根 5 分鐘 K 線成交額 1,000 USDT、價格 1.0；spikes 指定某根 K 線的 (成交額, 收盤價)。"""

    def __init__(self, spikes=None, fail=()):
        self.spikes = spikes or {}
        self.fail = set(fail)
        self.weight_used = 0
        self.request_count = 0
        self.kline_calls = []

    def get_usdt_symbols(self):
        return {"AAAUSDT", "BBBUSDT", "COLDUSDT"}

    def get_ticker_24hr(self):
        return [
            {"symbol": "AAAUSDT", "last_price": 1.0, "quote_volume": 500_000, "price_change_pct": 0},
            {"symbol": "BBBUSDT", "last_price": 1.0, "quote_volume": 300_000, "price_change_pct": 0},
            {"symbol": "COLDUSDT", "last_price": 1.0, "quote_volume": 5_000, "price_change_pct": 0},
            {"symbol": "XXXBTC", "last_price": 1.0, "quote_volume": 9e9, "price_change_pct": 0},
        ]

    def get_klines(self, symbol, interval, start_ms, end_ms, limit=1000):
        self.kline_calls.append((symbol, start_ms, end_ms, limit))
        if symbol in self.fail:
            raise MexcError("boom")
        out = []
        t = (start_ms // BAR) * BAR
        while t <= end_ms:
            qv, close = self.spikes.get((symbol, t), (1000.0, 1.0))
            out.append({"open_time": t, "open": 1.0, "high": max(1.0, close), "low": min(1.0, close),
                        "close": close, "volume": qv, "close_time": t + BAR - 1, "quote_volume": qv})
            t += BAR
        return out


NOW = 1_766_000_000_000 // BAR * BAR + 2 * MIN  # 不在邊界上的「現在」
EVAL_TO = NOW // BAR * BAR


def test_first_run_spike_detected_and_cold_coin_skipped(cfg):
    spike_bar = EVAL_TO - BAR  # 最後一根已收盤 K 線
    client = FakeClient(spikes={("AAAUSDT", spike_bar): (60_000.0, 1.10)})
    n = scan.run(cfg, now_ms=NOW, client=client)
    assert n >= 2  # R1 + R2
    syms = {c[0] for c in client.kline_calls}
    assert syms == {"AAAUSDT", "BBBUSDT"}  # 冷門幣與非 USDT 不抓
    state = json.load(open(cfg["paths"]["state_file"]))
    assert state["last_scan_end_ms"] == EVAL_TO
    assert state["retry_from"] == {}
    files = os.listdir(cfg["paths"]["events_dir"])
    lines = open(os.path.join(cfg["paths"]["events_dir"], files[0])).read().splitlines()
    rules_hit = {json.loads(l)["rule"] for l in lines}
    assert rules_hit == {"R1", "R2"}


def test_window_spanning_old_scan_boundary_is_covered_once(cfg):
    """上次掃到 T；突破發生在 T 前後跨界的區間，下次掃描仍抓得到，且同一區間不重算。"""
    t_prev = EVAL_TO - 30 * MIN
    json.dump({"last_scan_end_ms": t_prev, "cooldowns": {}}, open(cfg["paths"]["state_file"], "w"))
    # 突破 K 線在 t_prev 之後的第一根，包含它的視窗 end 都 > t_prev
    client = FakeClient(spikes={("AAAUSDT", t_prev): (60_000.0, 1.0)})
    scan.run(cfg, now_ms=NOW, client=client)
    ev_dir = cfg["paths"]["events_dir"]
    evs = [json.loads(l) for f in os.listdir(ev_dir) for l in open(os.path.join(ev_dir, f))]
    r1 = [e for e in evs if e["rule"] == "R1"]
    assert len(r1) == 3  # 3 個視窗都含這根，都記錄
    notified = [e for e in r1 if e["notified"]]
    assert len(notified) == 1  # 但冷卻只推播第一個
    assert notified[0]["ts_ms"] == t_prev + 5 * MIN


def test_failed_symbol_is_retried_from_its_own_start(cfg):
    client = FakeClient(fail={"BBBUSDT"})
    scan.run(cfg, now_ms=NOW, client=client)
    state = json.load(open(cfg["paths"]["state_file"]))
    first_from = EVAL_TO - 30 * MIN
    assert state["retry_from"] == {"BBBUSDT": first_from}

    # 下一次（30 分鐘後）：BBB 要從上次沒掃到的地方開始抓
    client2 = FakeClient()
    scan.run(cfg, now_ms=NOW + 30 * MIN, client=client2)
    starts = {c[0]: c[1] for c in client2.kline_calls}
    base = cfg["scan"]["baseline_hours"] * 60 * MIN + 15 * MIN
    assert starts["BBBUSDT"] == first_from - base
    assert starts["AAAUSDT"] == EVAL_TO - base
    state = json.load(open(cfg["paths"]["state_file"]))
    assert state["retry_from"] == {}


def test_long_gap_is_capped(cfg):
    json.dump({"last_scan_end_ms": EVAL_TO - 3 * 24 * 60 * MIN}, open(cfg["paths"]["state_file"], "w"))
    client = FakeClient()
    scan.run(cfg, now_ms=NOW, client=client)
    _, start, end, limit = client.kline_calls[0]
    assert limit <= 1000
    assert start == EVAL_TO - cfg["scan"]["max_lookback_minutes"] * MIN - 15 * MIN - 24 * 60 * MIN


def test_market_failure_does_not_advance_state(cfg):
    class Down(FakeClient):
        def get_ticker_24hr(self):
            raise MexcError("down")
    with pytest.raises(MexcError):
        scan.run(cfg, now_ms=NOW, client=Down())
    assert not os.path.exists(cfg["paths"]["state_file"])


def test_too_soon_does_nothing(cfg):
    json.dump({"last_scan_end_ms": EVAL_TO}, open(cfg["paths"]["state_file"], "w"))
    client = FakeClient()
    assert scan.run(cfg, now_ms=NOW, client=client) == 0
    assert client.kline_calls == []


def _events(cfg):
    ev_dir = cfg["paths"]["events_dir"]
    if not os.path.exists(ev_dir):
        return []
    return [json.loads(l) for f in os.listdir(ev_dir) for l in open(os.path.join(ev_dir, f))]


def test_late_last_bar_is_retried_not_lost(cfg):
    """最後一根（+20% 急漲）晚到：這次不算它，下次一定補到。"""
    spike = EVAL_TO - BAR

    class Late(FakeClient):
        def get_klines(self, symbol, interval, start_ms, end_ms, limit=1000):
            out = super().get_klines(symbol, interval, start_ms, end_ms, limit)
            return [k for k in out if k["open_time"] < spike] if self.late else out

    c1 = Late(spikes={("AAAUSDT", spike): (1000.0, 1.2)})
    c1.late = True
    scan.run(cfg, now_ms=NOW, client=c1)
    assert not [e for e in _events(cfg) if e["rule"] == "R2"]
    state = json.load(open(cfg["paths"]["state_file"]))
    assert state["retry_from"]["AAAUSDT"] == spike

    c2 = Late(spikes={("AAAUSDT", spike): (1000.0, 1.2)})
    c2.late = False
    scan.run(cfg, now_ms=NOW + 30 * MIN, client=c2)
    r2 = [e for e in _events(cfg) if e["rule"] == "R2"]
    assert r2 and r2[0]["ts_ms"] == EVAL_TO and r2[0]["notified"]


def test_two_scans_equal_one_scan(cfg, tmp_path):
    """分兩次掃與一次掃完，觸發的事件完全相同（不重複、不遺漏）。"""
    spikes = {("AAAUSDT", EVAL_TO - 35 * MIN): (1000.0, 1.10),
              ("BBBUSDT", EVAL_TO - 30 * MIN): (1000.0, 0.90),
              ("AAAUSDT", EVAL_TO - 5 * MIN): (90_000.0, 1.0)}
    json.dump({"last_scan_end_ms": EVAL_TO - 60 * MIN}, open(cfg["paths"]["state_file"], "w"))
    scan.run(cfg, now_ms=NOW - 30 * MIN, client=FakeClient(spikes=spikes))
    scan.run(cfg, now_ms=NOW, client=FakeClient(spikes=spikes))
    split = sorted(e["id"] for e in _events(cfg))

    cfg2 = copy.deepcopy(cfg)
    cfg2["paths"]["events_dir"] = str(tmp_path / "ev2")
    cfg2["paths"]["state_file"] = str(tmp_path / "st2.json")
    json.dump({"last_scan_end_ms": EVAL_TO - 60 * MIN}, open(cfg2["paths"]["state_file"], "w"))
    scan.run(cfg2, now_ms=NOW, client=FakeClient(spikes=spikes))
    whole = sorted(e["id"] for e in _events(cfg2))
    assert split == whole and len(whole) >= 3


def test_rate_limit_stops_loop_and_retries_rest(cfg):
    class Banned(FakeClient):
        def get_klines(self, symbol, *a, **k):
            self.kline_calls.append((symbol,))
            raise MexcRateLimitError("418")
    c = Banned()
    scan.run(cfg, now_ms=NOW, client=c)
    assert len(c.kline_calls) == 1  # 第一個就停，不再打第二個
    state = json.load(open(cfg["paths"]["state_file"]))
    assert set(state["retry_from"]) == {"AAAUSDT", "BBBUSDT"}


def test_unexpected_error_on_one_symbol_does_not_crash(cfg):
    class Weird(FakeClient):
        def get_klines(self, symbol, *a, **k):
            if symbol == "AAAUSDT":
                raise ValueError("bad payload")
            return super().get_klines(symbol, *a, **k)
    scan.run(cfg, now_ms=NOW, client=Weird())
    state = json.load(open(cfg["paths"]["state_file"]))
    assert list(state["retry_from"]) == ["AAAUSDT"]


def test_deadline_defers_remaining_symbols(cfg):
    ticks = iter([0, 0, 10_000, 10_000, 10_000])
    c = FakeClient()
    scan.run(cfg, now_ms=NOW, client=c, clock=lambda: next(ticks))
    assert [x[0] for x in c.kline_calls] == ["AAAUSDT"]
    state = json.load(open(cfg["paths"]["state_file"]))
    assert list(state["retry_from"]) == ["BBBUSDT"]


def test_gap_beyond_max_lookback_is_recorded(cfg):
    old = EVAL_TO - 5 * 24 * 60 * MIN
    json.dump({"last_scan_end_ms": old}, open(cfg["paths"]["state_file"], "w"))
    scan.run(cfg, now_ms=NOW, client=FakeClient())
    state = json.load(open(cfg["paths"]["state_file"]))
    assert state["gaps"] == [[old, EVAL_TO - cfg["scan"]["max_lookback_minutes"] * MIN]]


def test_config_exceeding_kline_limit_refuses_to_start(cfg):
    cfg["scan"]["max_lookback_minutes"] = 5000
    with pytest.raises(ValueError):
        scan.run(cfg, now_ms=NOW, client=FakeClient())


def test_scan_backfills_old_event(cfg):
    """掃描時順便回填：2 小時前的事件應填入 price_1h，4h/24h 還沒到期保持空值。"""
    from radar import storage
    ts = EVAL_TO - 2 * 60 * MIN
    ev = {"id": f"AAAUSDT-R2-{ts}", "ts_ms": ts, "ts_utc": "x", "symbol": "AAAUSDT", "rule": "R2",
          "price": 0.8, "price_1h": None, "price_4h": None, "price_24h": None,
          "ret_1h_pct": None, "ret_4h_pct": None, "ret_24h_pct": None}
    import datetime as dt
    month = dt.datetime.fromtimestamp(ts / 1000, dt.timezone.utc).strftime("%Y-%m")
    os.makedirs(cfg["paths"]["events_dir"], exist_ok=True)
    path = os.path.join(cfg["paths"]["events_dir"], f"{month}.jsonl")
    storage.rewrite_events(path, [ev])
    scan.run(cfg, now_ms=NOW, client=FakeClient())
    got = [e for e in storage.load_events(path) if e["id"] == ev["id"]][0]
    assert got["price_1h"] == 1.0 and got["ret_1h_pct"] == 25.0
    assert got["price_4h"] is None and got["price_24h"] is None


def test_events_have_detection_fields(cfg):
    spike_bar = EVAL_TO - BAR
    client = FakeClient(spikes={("AAAUSDT", spike_bar): (1000.0, 1.10)})
    scan.run(cfg, now_ms=NOW, client=client)
    ev = [e for e in _events(cfg) if e["rule"] == "R2"][0]
    assert ev["detected_at_ms"] == NOW
    assert ev["price_at_detect"] == 1.10
    assert ev["detect_delay_min"] == round((NOW - ev["ts_ms"]) / MIN, 1)


def test_notify_happens_before_backfill(cfg, monkeypatch):
    order = []
    monkeypatch.setattr(scan.notify, "send", lambda *a, **k: order.append("notify"))
    monkeypatch.setattr(scan, "run_backfill",
                        lambda *a, **k: order.append("backfill") or
                        {"filled": 0, "missing": 0, "pending": 0, "symbols": 0, "stopped": None})
    scan.run(cfg, now_ms=NOW, client=FakeClient())
    assert order == ["notify", "backfill"]


def test_corrupt_events_file_sends_alert_and_keeps_scan(cfg, monkeypatch):
    from radar.storage import EventsError
    alerts = []
    monkeypatch.setattr(scan.notify, "send_alert", lambda text, c: alerts.append(text))

    def boom(*a, **k):
        raise EventsError("bad line")
    monkeypatch.setattr(scan, "run_backfill", boom)
    scan.run(cfg, now_ms=NOW, client=FakeClient())
    assert alerts and "損壞" in alerts[0]
    state = json.load(open(cfg["paths"]["state_file"]))
    assert state["last_scan_end_ms"] == EVAL_TO


# ---------------------------------------------------------------- 多市場（現貨＋合約）

def test_market_config_overrides_only_market_fields(cfg):
    cfg["markets"] = {"spot": {"enabled": True, "label": "現貨"},
                      "futures": {"enabled": True, "label": "合約", "base_url": "https://f.example",
                                  "min_quote_volume_24h": 7, "trade_url": "https://t/{symbol}",
                                  "events_dir": "ev_f", "state_file": "st_f.json"}}
    f = scan.market_config(cfg, "futures")
    assert f["market"] == "futures" and f["market_label"] == "合約"
    assert f["mexc"]["base_url"] == "https://f.example"
    assert f["scan"]["min_quote_volume_24h"] == 7
    assert f["paths"] == {"events_dir": "ev_f", "state_file": "st_f.json"}
    assert f["rules"] == cfg["rules"] and f["cooldown"] == cfg["cooldown"]
    s = scan.market_config(cfg, "spot")
    assert s["paths"] == cfg["paths"] and s["mexc"] == cfg["mexc"]
    assert cfg["mexc"]["base_url"] != "https://f.example"  # 原設定沒被改到


def test_enabled_markets(cfg):
    cfg.pop("markets", None)
    assert scan.enabled_markets(cfg) == ["spot"]
    cfg["markets"] = {"spot": {"enabled": False}, "futures": {}}
    assert scan.enabled_markets(cfg) == ["futures"]
    cfg["markets"] = {"options": {}}
    with pytest.raises(ValueError):
        scan.enabled_markets(cfg)


def test_repo_config_scans_spot_and_futures_separately():
    with open(os.path.join(ROOT, "config.yaml"), encoding="utf-8") as f:
        c = yaml.safe_load(f)
    assert scan.enabled_markets(c) == ["spot", "futures"]
    s, f = scan.market_config(c, "spot"), scan.market_config(c, "futures")
    assert s["paths"]["events_dir"] != f["paths"]["events_dir"]
    assert s["paths"]["state_file"] != f["paths"]["state_file"]
    assert f["paths"]["events_dir"].startswith("data/") and f["paths"]["state_file"].startswith("data/")


def test_events_are_tagged_with_market(cfg):
    fcfg = scan.market_config(cfg, "futures")
    fcfg["paths"] = dict(cfg["paths"])  # 寫到暫存資料夾，不碰 repo 的 data/
    spike_t = EVAL_TO - BAR
    scan.run(fcfg, now_ms=NOW, client=FakeClient(spikes={("AAAUSDT", spike_t): (50_000.0, 1.0)}))
    path = os.path.join(fcfg["paths"]["events_dir"], os.listdir(fcfg["paths"]["events_dir"])[0])
    evs = [json.loads(l) for l in open(path, encoding="utf-8")]
    assert evs and all(e["market"] == "futures" for e in evs)


def test_main_runs_each_market_and_one_failure_does_not_block_other(cfg, monkeypatch):
    cfg["markets"] = {"spot": {"label": "現貨"}, "futures": {"label": "合約"}}
    monkeypatch.setattr(scan, "load_config", lambda: cfg)
    seen = []

    def fake_run(mcfg):
        seen.append(mcfg["market"])
        if mcfg["market"] == "spot":
            raise MexcError("spot down")
        return 0

    monkeypatch.setattr(scan, "run", fake_run)
    assert scan.main() == 1
    assert seen == ["spot", "futures"]
