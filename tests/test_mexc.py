from unittest import mock

import pytest
import requests

from radar import mexc
from radar.mexc import MexcBudgetError, MexcClient, MexcError, MexcRateLimitError

CFG = {
    "base_url": "https://api.mexc.com",
    "timeout_sec": 5,
    "max_retries": 3,
    "backoff_base_sec": 0.5,
    "min_interval_sec": 0,
    "max_weight_per_run": 200,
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


def make(cfg=None):
    c = MexcClient(cfg or CFG)
    c.session = mock.Mock()
    return c


def test_usdt_symbols_filters():
    c = make()
    c.session.get.return_value = resp(json_data={"symbols": [
        {"symbol": "BTCUSDT", "quoteAsset": "USDT", "status": "1", "isSpotTradingAllowed": True},
        {"symbol": "ETHBTC", "quoteAsset": "BTC", "status": "1", "isSpotTradingAllowed": True},
        {"symbol": "OFFUSDT", "quoteAsset": "USDT", "status": "3", "isSpotTradingAllowed": True},
        {"symbol": "NOTRADEUSDT", "quoteAsset": "USDT", "status": "1", "isSpotTradingAllowed": False},
        {"symbol": "OLDUSDT", "quoteAsset": "USDT", "status": "ENABLED"},
    ]})
    assert c.get_usdt_symbols() == {"BTCUSDT", "OLDUSDT"}
    assert c.weight_used == mexc.WEIGHT_EXCHANGE_INFO
    url = c.session.get.call_args[0][0]
    assert url == "https://api.mexc.com/api/v3/exchangeInfo"
    assert c.session.get.call_args.kwargs["timeout"] == 5


def test_ticker_converts_strings_and_percent():
    c = make()
    c.session.get.return_value = resp(json_data=[
        {"symbol": "BTCUSDT", "lastPrice": "100.5", "quoteVolume": "123456.7",
         "priceChangePercent": "0.052"},
        {"symbol": "BAD"},  # 缺欄位 -> 0.0
    ])
    t = c.get_ticker_24hr()
    assert t[0] == {"symbol": "BTCUSDT", "last_price": 100.5,
                    "quote_volume": 123456.7, "price_change_pct": pytest.approx(5.2)}
    assert isinstance(t[0]["last_price"], float)
    assert t[1]["quote_volume"] == 0.0
    assert c.weight_used == mexc.WEIGHT_TICKER_24HR_ALL


def test_klines_parse_sorted_and_params():
    c = make()
    c.session.get.return_value = resp(json_data=[
        [2000, "2", "3", "1", "2.5", "10", 2299, "25"],
        [1000, "1", "2", "0.5", "1.5", "20", 1299, "30"],
    ])
    k = c.get_klines("BTCUSDT", "5m", 1000, 3000, limit=5000)
    assert [r["open_time"] for r in k] == [1000, 2000]
    assert k[0] == {"open_time": 1000, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5,
                    "volume": 20.0, "close_time": 1299, "quote_volume": 30.0}
    params = c.session.get.call_args.kwargs["params"]
    assert params == {"symbol": "BTCUSDT", "interval": "5m", "startTime": 1000,
                      "endTime": 3000, "limit": 1000}
    assert c.weight_used == 1


def test_klines_rejects_bad_interval():
    c = make()
    with pytest.raises(ValueError):
        c.get_klines("BTCUSDT", "1h", 0, 1)


def test_retry_on_timeout_then_success(no_sleep):
    c = make()
    c.session.get.side_effect = [requests.Timeout("t"), requests.ConnectionError("c"),
                                 resp(json_data=[])]
    assert c.get_klines("X", "5m", 0, 1) == []
    assert c.session.get.call_count == 3
    assert [x.args[0] for x in no_sleep.call_args_list] == [0.5, 1.0]  # 指數退避
    assert c.weight_used == 3


def test_retry_after_respected(no_sleep):
    c = make()
    c.session.get.side_effect = [resp(429, headers={"Retry-After": "7"}), resp(json_data=[])]
    c.get_klines("X", "5m", 0, 1)
    assert no_sleep.call_args_list[-1].args[0] == 7.0


def test_5xx_exhausts_retries():
    c = make()
    c.session.get.return_value = resp(503, text="busy")
    with pytest.raises(MexcError):
        c.get_klines("X", "5m", 0, 1)
    assert c.session.get.call_count == 4  # 1 + 3 retries


def test_4xx_not_retried():
    c = make()
    c.session.get.return_value = resp(400, text="bad symbol")
    with pytest.raises(MexcError) as ei:
        c.get_klines("X", "5m", 0, 1)
    assert not isinstance(ei.value, MexcBudgetError)
    assert c.session.get.call_count == 1


def test_budget_error_before_request():
    c = make(dict(CFG, max_weight_per_run=45))
    c.session.get.return_value = resp(json_data=[])
    c.get_ticker_24hr()  # 40
    with pytest.raises(MexcBudgetError):
        c.get_usdt_symbols()  # +10 > 45
    assert c.session.get.call_count == 1
    assert issubclass(MexcBudgetError, MexcError)


def test_throttle_sleeps_between_requests(no_sleep):
    c = make(dict(CFG, min_interval_sec=0.2))
    c.session.get.return_value = resp(json_data=[])
    c.get_klines("X", "5m", 0, 1)
    c.get_klines("X", "5m", 0, 1)
    assert no_sleep.call_count == 1
    assert 0 < no_sleep.call_args.args[0] <= 0.2


@pytest.mark.parametrize("status", [418, 403])
def test_ban_status_raises_rate_limit_immediately(status, no_sleep):
    c = make()
    c.session.get.return_value = resp(status, text="banned")
    with pytest.raises(MexcRateLimitError):
        c.get_klines("X", "5m", 0, 1)
    assert c.session.get.call_count == 1
    assert no_sleep.call_count == 0
    assert issubclass(MexcRateLimitError, MexcError)


def test_429_exhausted_raises_rate_limit():
    c = make()
    c.session.get.return_value = resp(429, text="slow down")
    with pytest.raises(MexcRateLimitError):
        c.get_klines("X", "5m", 0, 1)
    assert c.session.get.call_count == 4


def test_5xx_exhausted_is_not_rate_limit():
    c = make()
    c.session.get.return_value = resp(502)
    with pytest.raises(MexcError) as ei:
        c.get_klines("X", "5m", 0, 1)
    assert not isinstance(ei.value, MexcRateLimitError)


def test_retry_on_any_request_exception():
    c = make()
    c.session.get.side_effect = [requests.exceptions.ChunkedEncodingError("x"),
                                 requests.exceptions.SSLError("y"), resp(json_data=[])]
    assert c.get_klines("X", "5m", 0, 1) == []
    assert c.session.get.call_count == 3


def test_invalid_json_raises_mexc_error():
    c = make()
    r = resp()
    r.json.side_effect = requests.exceptions.JSONDecodeError("bad", "doc", 0)
    c.session.get.return_value = r
    with pytest.raises(MexcError):
        c.get_ticker_24hr()


ERR_BODY = {"code": 700003, "msg": "error"}


@pytest.mark.parametrize("data", [ERR_BODY, [], None, {"symbols": "x"}, "oops"])
def test_exchange_info_bad_shape(data):
    c = make()
    c.session.get.return_value = resp(json_data=data)
    with pytest.raises(MexcError):
        c.get_usdt_symbols()


def test_exchange_info_bad_item():
    c = make()
    c.session.get.return_value = resp(json_data={"symbols": ["notadict"]})
    with pytest.raises(MexcError):
        c.get_usdt_symbols()


@pytest.mark.parametrize("data", [ERR_BODY, None, "oops", 5])
def test_ticker_bad_shape(data):
    c = make()
    c.session.get.return_value = resp(json_data=data)
    with pytest.raises(MexcError):
        c.get_ticker_24hr()


def test_ticker_single_dict_ok():
    c = make()
    c.session.get.return_value = resp(json_data={"symbol": "A", "lastPrice": "1"})
    assert c.get_ticker_24hr()[0]["last_price"] == 1.0


@pytest.mark.parametrize("data", [
    ERR_BODY,
    "oops",
    [[1, "1", "1", "1", "1", "1", 2]],          # 只有 7 欄
    ["notalist"],
    [[1, "1", "1", "1", "abc", "1", 2, "3"]],   # 數字轉不過
    [[None, "1", "1", "1", "1", "1", 2, "3"]],
])
def test_klines_bad_shape(data):
    c = make()
    c.session.get.return_value = resp(json_data=data)
    with pytest.raises(MexcError):
        c.get_klines("X", "5m", 0, 1)


def test_no_auth_code():
    import inspect
    src = inspect.getsource(mexc).lower()
    for bad in ("x-mexc-apikey", "signature", "hmac", "secret", "/order"):
        assert bad not in src
