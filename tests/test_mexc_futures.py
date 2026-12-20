"""合約行情客戶端：用假的 HTTP 回應測試解析（不連網路）。"""

from unittest import mock

import pytest

from radar import mexc
from radar.mexc import MexcError, MexcRateLimitError
from radar.mexc_futures import MexcFuturesClient

CFG = {
    "base_url": "https://api.mexc.com",
    "timeout_sec": 5,
    "max_retries": 2,
    "backoff_base_sec": 0.5,
    "min_interval_sec": 0,
    "max_weight_per_run": 100,
}


def resp(status=200, json_data=None, headers=None, text=""):
    r = mock.Mock()
    r.status_code = status
    r.json.return_value = json_data
    r.headers = headers or {}
    r.text = text
    return r


@pytest.fixture(autouse=True)
def no_sleep():
    with mock.patch.object(mexc.time, "sleep") as s:
        yield s


def make():
    c = MexcFuturesClient(CFG)
    c.session = mock.Mock()
    return c


def test_symbols_only_live_usdt_contracts():
    c = make()
    c.session.get.return_value = resp(json_data={"success": True, "code": 0, "data": [
        {"symbol": "BTC_USDT", "quoteCoin": "USDT", "settleCoin": "USDT", "state": 0},
        {"symbol": "ETH_USDT", "quoteCoin": "USDT", "settleCoin": "USDT", "state": 1},
        {"symbol": "BTC_USD", "quoteCoin": "USD", "settleCoin": "BTC", "state": 0},
    ]})
    assert c.get_usdt_symbols() == {"BTC_USDT"}
    assert c.session.get.call_args[0][0] == "https://api.mexc.com/api/v1/contract/detail"


def test_ticker_uses_turnover_and_percent():
    c = make()
    c.session.get.return_value = resp(json_data={"success": True, "code": 0, "data": [
        {"symbol": "BTC_USDT", "lastPrice": 100000.5, "amount24": 1.5e9, "volume24": 9e6,
         "riseFallRate": 0.014},
    ]})
    t = c.get_ticker_24hr()
    assert t == [{"symbol": "BTC_USDT", "last_price": 100000.5, "quote_volume": 1.5e9,
                  "price_change_pct": pytest.approx(1.4)}]


def test_klines_parse_arrays_seconds_and_amount():
    c = make()
    base = 1_797_700_000  # 秒，對齊 5 分鐘
    base -= base % 300
    c.session.get.return_value = resp(json_data={"success": True, "code": 0, "data": {
        "time": [base, base + 300],
        "open": [1, 2], "close": [2, 3], "high": [2.5, 3.5], "low": [0.5, 1.5],
        "vol": [10, 20], "amount": [1000.0, 2000.0],
    }})
    out = c.get_klines("BTC_USDT", "5m", base * 1000, (base + 600) * 1000 - 1)
    args, kwargs = c.session.get.call_args
    assert args[0] == "https://api.mexc.com/api/v1/contract/kline/BTC_USDT"
    assert kwargs["params"] == {"interval": "Min5", "start": base, "end": base + 599}
    assert [k["open_time"] for k in out] == [base * 1000, (base + 300) * 1000]
    assert out[0]["quote_volume"] == 1000.0 and out[1]["close"] == 3.0
    assert out[0]["close_time"] == base * 1000 + 300_000 - 1


def test_klines_drop_bars_outside_range():
    c = make()
    c.session.get.return_value = resp(json_data={"success": True, "code": 0, "data": {
        "time": [0, 600], "open": [1, 1], "close": [1, 1], "high": [1, 1], "low": [1, 1],
        "vol": [1, 1], "amount": [1, 1]}})
    out = c.get_klines("X_USDT", "5m", 300_000, 900_000)
    assert [k["open_time"] for k in out] == [600_000]


def test_api_error_in_200_body_raises():
    c = make()
    c.session.get.return_value = resp(json_data={"success": False, "code": 1001, "message": "bad"})
    with pytest.raises(MexcError):
        c.get_ticker_24hr()


def test_api_rate_limit_code_raises_rate_limit():
    c = make()
    c.session.get.return_value = resp(json_data={"success": False, "code": 510, "message": "too frequent"})
    with pytest.raises(MexcRateLimitError):
        c.get_klines("BTC_USDT", "5m", 0, 300_000)


def test_http_429_is_retried():
    c = make()
    c.session.get.side_effect = [resp(429), resp(json_data={"success": True, "code": 0, "data": []})]
    assert c.get_ticker_24hr() == []
    assert c.session.get.call_count == 2


def test_unknown_interval_rejected():
    with pytest.raises(ValueError):
        make().get_klines("BTC_USDT", "7m", 0, 1)
