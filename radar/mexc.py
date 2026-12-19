"""MEXC 現貨公開行情 API 客戶端（只用不需登入的 Market 端點）。

本模組刻意「沒有」任何 API key、簽章、下單相關程式碼。

端點與權重（依 MEXC spot v3 文件的已知值；撰寫時沙箱無法連到官方文件，
上線前請再對照 https://www.mexc.com/api-docs/spot-v3/market-data-endpoints 確認）：
- GET /api/v3/exchangeInfo           權重 10
- GET /api/v3/ticker/24hr（全市場）   權重 40（單一 symbol 為 1）
- GET /api/v3/klines                 權重 1，limit 預設 500、最大 1000
  interval 可用值：1m 5m 15m 30m 60m 4h 1d 1W 1M（注意 1 小時是 "60m"，不是 "1h"）
- IP 限流：每個端點每 10 秒 500 權重；超過回 429，持續違規可能回 418（封 IP）。
"""

from __future__ import annotations

import logging
import time
from typing import Any

import requests

log = logging.getLogger(__name__)

# 各端點權重（估計值，見模組說明）
WEIGHT_EXCHANGE_INFO = 10
WEIGHT_TICKER_24HR_ALL = 40
WEIGHT_KLINES = 1

KLINE_MAX_LIMIT = 1000
VALID_INTERVALS = {"1m", "5m", "15m", "30m", "60m", "4h", "1d", "1W", "1M"}

# exchangeInfo 的 status：新版文件為 "1"=上線、"2"=暫停、"3"=下架；舊版曾用 "ENABLED"
ONLINE_STATUSES = {"1", "ENABLED"}

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
# 418 = IP 被封；403 = WAF/限制。立刻停手、不重試，避免越打越久
BAN_STATUS = {418, 403}
MAX_BACKOFF_SEC = 60.0


class MexcError(Exception):
    """呼叫 MEXC 失敗（重試用完或不可重試的錯誤）。"""


class MexcRateLimitError(MexcError):
    """被 MEXC 限流或封鎖（HTTP 418/403，或 429 重試用完）。呼叫端應立刻停止本次所有請求。"""


class MexcBudgetError(MexcError):
    """本次執行的權重預算即將超過 max_weight_per_run，主動中止。"""


def _f(value: Any) -> float:
    """MEXC 數字多半以字串回傳，統一轉 float；空值視為 0.0。"""
    if value is None or value == "":
        return 0.0
    return float(value)


class MexcClient:
    def __init__(self, cfg: dict):
        self.base_url = str(cfg.get("base_url", "https://api.mexc.com")).rstrip("/")
        self.timeout_sec = float(cfg.get("timeout_sec", 10))
        self.max_retries = int(cfg.get("max_retries", 3))
        self.backoff_base_sec = float(cfg.get("backoff_base_sec", 1.0))
        self.min_interval_sec = float(cfg.get("min_interval_sec", 0.1))
        self.max_weight_per_run = int(cfg.get("max_weight_per_run", 1000))
        self.weight_used = 0
        self.request_count = 0
        self._last_request_at: float | None = None
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "crypto-radar/0.1"})

    # ------------------------------------------------------------------ 內部
    def _throttle(self) -> None:
        if self._last_request_at is not None and self.min_interval_sec > 0:
            wait = self.min_interval_sec - (time.monotonic() - self._last_request_at)
            if wait > 0:
                time.sleep(wait)
        self._last_request_at = time.monotonic()

    def _backoff(self, attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return min(max(float(retry_after), 0.0), MAX_BACKOFF_SEC)
            except ValueError:
                pass
        return min(self.backoff_base_sec * (2 ** attempt), MAX_BACKOFF_SEC)

    def _get(self, path: str, params: dict | None, weight: int) -> Any:
        if self.weight_used + weight > self.max_weight_per_run:
            raise MexcBudgetError(
                f"weight budget exceeded: used={self.weight_used} + {weight} "
                f"> max={self.max_weight_per_run} ({path})"
            )
        url = self.base_url + path
        last_err: str = ""
        last_status: int | None = None
        for attempt in range(self.max_retries + 1):
            self._throttle()
            # 每次實際送出的請求都會被 MEXC 計權重，重試也算
            self.weight_used += weight
            self.request_count += 1
            retry_after = None
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout_sec)
            except requests.RequestException as e:
                last_err = f"{type(e).__name__}: {e}"
                last_status = None
            else:
                status = resp.status_code
                if status == 200:
                    try:
                        return resp.json()
                    except ValueError as e:  # 含 json.JSONDecodeError / requests 的 JSONDecodeError
                        raise MexcError(f"invalid JSON from {path}: {e}") from e
                body = (resp.text or "")[:200]
                if status in BAN_STATUS:
                    raise MexcRateLimitError(f"HTTP {status} from {path} (rate-limited/banned): {body}")
                if status not in RETRYABLE_STATUS:
                    raise MexcError(f"HTTP {status} from {path}: {body}")
                last_err = f"HTTP {status}: {body}"
                last_status = status
                retry_after = resp.headers.get("Retry-After")
            if attempt < self.max_retries:
                delay = self._backoff(attempt, retry_after)
                log.warning("MEXC %s failed (%s); retry %d/%d in %.1fs",
                            path, last_err, attempt + 1, self.max_retries, delay)
                time.sleep(delay)
                # 重試前再檢查一次預算
                if self.weight_used + weight > self.max_weight_per_run:
                    raise MexcBudgetError(
                        f"weight budget exceeded during retry: used={self.weight_used} ({path})"
                    )
        msg = f"{path} failed after {self.max_retries + 1} attempts: {last_err}"
        if last_status == 429:
            raise MexcRateLimitError(msg)
        raise MexcError(msg)

    # ------------------------------------------------------------------ 公開
    def get_usdt_symbols(self) -> set[str]:
        data = self._get("/api/v3/exchangeInfo", None, WEIGHT_EXCHANGE_INFO)
        if not isinstance(data, dict) or not isinstance(data.get("symbols"), list):
            raise MexcError(f"exchangeInfo: unexpected response shape: {str(data)[:200]}")
        out: set[str] = set()
        try:
            for s in data["symbols"]:
                if s.get("quoteAsset") != "USDT":
                    continue
                if str(s.get("status")) not in ONLINE_STATUSES:
                    continue
                if s.get("isSpotTradingAllowed") is False:
                    continue
                out.add(s["symbol"])
        except (AttributeError, KeyError, TypeError, ValueError, IndexError) as e:
            raise MexcError(f"exchangeInfo: parse error: {type(e).__name__}: {e}") from e
        return out

    def get_ticker_24hr(self) -> list[dict]:
        data = self._get("/api/v3/ticker/24hr", None, WEIGHT_TICKER_24HR_ALL)
        if isinstance(data, dict):  # 保險：單一 symbol 時回傳物件
            if "symbol" not in data:  # 例如 200 卻回 {"code":..,"msg":..}
                raise MexcError(f"ticker/24hr: unexpected response shape: {str(data)[:200]}")
            data = [data]
        if not isinstance(data, list):
            raise MexcError(f"ticker/24hr: unexpected response shape: {str(data)[:200]}")
        out = []
        for t in data:
            try:
                out.append({
                    "symbol": t["symbol"],
                    "last_price": _f(t.get("lastPrice")),
                    "quote_volume": _f(t.get("quoteVolume")),
                    # MEXC 的 priceChangePercent 是比例（0.052 = +5.2%），這裡轉成百分比
                    "price_change_pct": _f(t.get("priceChangePercent")) * 100.0,
                })
            except (AttributeError, KeyError, TypeError, ValueError) as e:
                log.warning("skip malformed ticker %r: %s", t, e)
        return out

    def get_klines(self, symbol: str, interval: str, start_ms: int, end_ms: int,
                   limit: int = 1000) -> list[dict]:
        if interval not in VALID_INTERVALS:
            raise ValueError(f"unsupported MEXC interval {interval!r}; use one of {sorted(VALID_INTERVALS)}")
        params = {
            "symbol": symbol,
            "interval": interval,
            "startTime": int(start_ms),
            "endTime": int(end_ms),
            "limit": max(1, min(int(limit), KLINE_MAX_LIMIT)),
        }
        data = self._get("/api/v3/klines", params, WEIGHT_KLINES)
        if data is None:
            data = []
        if not isinstance(data, list):
            raise MexcError(f"klines {symbol}: unexpected response shape: {str(data)[:200]}")
        out = []
        # 陣列順序：[open_time, open, high, low, close, volume, close_time, quote_volume]
        for k in data:
            if not isinstance(k, list) or len(k) < 8:
                raise MexcError(f"klines {symbol}: bad kline row: {str(k)[:200]}")
            try:
                out.append({
                    "open_time": int(k[0]),
                    "open": _f(k[1]),
                    "high": _f(k[2]),
                    "low": _f(k[3]),
                    "close": _f(k[4]),
                    "volume": _f(k[5]),
                    "close_time": int(k[6]),
                    "quote_volume": _f(k[7]),
                })
            except (ValueError, TypeError, IndexError, KeyError) as e:
                raise MexcError(f"klines {symbol}: parse error: {type(e).__name__}: {e}") from e
        out.sort(key=lambda r: r["open_time"])
        return out
