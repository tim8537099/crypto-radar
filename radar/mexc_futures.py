"""MEXC 合約（永續期貨）公開行情 API 客戶端（只用不需登入的 Market 端點）。

本模組刻意「沒有」任何 API key、簽章、下單相關程式碼。
對外介面和 radar.mexc.MexcClient 一樣（get_usdt_symbols / get_ticker_24hr / get_klines），
回傳的欄位格式也一樣，所以 scan.py、rules.py、backfill.py 不用知道現在掃的是現貨還是合約。

端點與限流（依 MEXC futures 文件 https://www.mexc.com/api-docs/futures/market-endpoints）：
- GET /api/v1/contract/detail          全部合約資訊
- GET /api/v1/contract/ticker          不帶 symbol 時回傳全部合約行情；每 2 秒最多 10 次
- GET /api/v1/contract/kline/{symbol}  每 2 秒最多 20 次；一次最多 2000 根；
  interval 用 Min1 / Min5 / Min15 / Min30 / Min60 / Hour4 / Hour8 / Day1 / Week1 / Month1；
  start / end 是「秒」不是毫秒
合約 API 沒有現貨那種權重制，這裡每個請求算 1 點，沿用 max_weight_per_run 當作請求數上限。
合約 API 出錯時常回 HTTP 200 但 success=false，要另外檢查。
"""

from __future__ import annotations

import logging
from typing import Any

from radar.mexc import MexcClient, MexcError, MexcRateLimitError, _f

log = logging.getLogger(__name__)

WEIGHT_PER_REQUEST = 1
KLINE_MAX_LIMIT = 2000

# config 沿用現貨的寫法（5m），這裡轉成合約 API 的名稱
INTERVAL_MAP = {
    "1m": "Min1", "5m": "Min5", "15m": "Min15", "30m": "Min30", "60m": "Min60",
    "4h": "Hour4", "8h": "Hour8", "1d": "Day1", "1W": "Week1", "1M": "Month1",
}
INTERVAL_MS = {
    "1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "60m": 3_600_000,
    "4h": 14_400_000, "8h": 28_800_000, "1d": 86_400_000,
}

# 合約 API 的錯誤碼：510 = 請求太頻繁
RATE_LIMIT_CODES = {510}


class MexcFuturesClient(MexcClient):
    """沿用 MexcClient 的節流、重試、逾時與預算控制，只換端點與解析方式。"""

    def _get_data(self, path: str, params: dict | None) -> Any:
        resp = self._get(path, params, WEIGHT_PER_REQUEST)
        if not isinstance(resp, dict):
            raise MexcError(f"{path}: unexpected response shape: {str(resp)[:200]}")
        if resp.get("success") is False or resp.get("code") not in (0, None):
            code = resp.get("code")
            msg = f"{path}: API error code={code} {str(resp.get('message') or resp.get('msg') or '')[:200]}"
            if code in RATE_LIMIT_CODES:
                raise MexcRateLimitError(msg)
            raise MexcError(msg)
        return resp.get("data")

    # ------------------------------------------------------------------ 公開
    def get_usdt_symbols(self) -> set[str]:
        """上線中、以 USDT 計價並以 USDT 結算的合約，例如 BTC_USDT。"""
        data = self._get_data("/api/v1/contract/detail", None)
        if not isinstance(data, list):
            raise MexcError(f"contract/detail: unexpected response shape: {str(data)[:200]}")
        out: set[str] = set()
        for c in data:
            try:
                if c.get("quoteCoin") != "USDT" or c.get("settleCoin") != "USDT":
                    continue
                if c.get("state") not in (0, "0"):  # 0 = 正常交易
                    continue
                out.add(c["symbol"])
            except (AttributeError, KeyError, TypeError) as e:
                log.warning("skip malformed contract %r: %s", c, e)
        return out

    def get_ticker_24hr(self) -> list[dict]:
        data = self._get_data("/api/v1/contract/ticker", None)
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise MexcError(f"contract/ticker: unexpected response shape: {str(data)[:200]}")
        out = []
        for t in data:
            try:
                out.append({
                    "symbol": t["symbol"],
                    "last_price": _f(t.get("lastPrice")),
                    # amount24 = 24 小時成交額（USDT 合約以 USDT 計）
                    "quote_volume": _f(t.get("amount24")),
                    # riseFallRate 是比例（0.014 = +1.4%），轉成百分比
                    "price_change_pct": _f(t.get("riseFallRate")) * 100.0,
                })
            except (AttributeError, KeyError, TypeError, ValueError) as e:
                log.warning("skip malformed contract ticker %r: %s", t, e)
        return out

    def get_klines(self, symbol: str, interval: str, start_ms: int, end_ms: int,
                   limit: int = 1000) -> list[dict]:
        if interval not in INTERVAL_MAP:
            raise ValueError(f"unsupported futures interval {interval!r}; use one of {sorted(INTERVAL_MAP)}")
        if limit > KLINE_MAX_LIMIT:
            raise ValueError(f"futures kline limit is {KLINE_MAX_LIMIT}, asked {limit}")
        params = {
            "interval": INTERVAL_MAP[interval],
            "start": int(start_ms) // 1000,
            "end": int(end_ms) // 1000,
        }
        data = self._get_data(f"/api/v1/contract/kline/{symbol}", params)
        if data is None or data == []:
            return []
        if not isinstance(data, dict) or not isinstance(data.get("time"), list):
            raise MexcError(f"kline {symbol}: unexpected response shape: {str(data)[:200]}")
        bar_ms = INTERVAL_MS.get(interval, 0)
        out = []
        try:
            for i, t in enumerate(data["time"]):
                open_ms = int(t) * 1000
                if open_ms < start_ms or open_ms > end_ms:
                    continue
                out.append({
                    "open_time": open_ms,
                    "open": _f(data["open"][i]),
                    "high": _f(data["high"][i]),
                    "low": _f(data["low"][i]),
                    "close": _f(data["close"][i]),
                    "volume": _f(data["vol"][i]),          # 張數
                    "close_time": open_ms + bar_ms - 1,
                    "quote_volume": _f(data["amount"][i]),  # 成交額（USDT）
                })
        except (KeyError, IndexError, TypeError, ValueError) as e:
            raise MexcError(f"kline {symbol}: parse error: {type(e).__name__}: {e}") from e
        out.sort(key=lambda r: r["open_time"])
        return out
