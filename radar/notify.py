"""Discord 推播。

- webhook 網址只從環境變數 DISCORD_WEBHOOK_URL 讀取，絕不印出或記錄網址。
- 沒有設定 webhook 時，把訊息印在畫面上，不報錯（在 GitHub Actions 上另外印一行警告註記）。
- 訊息只陳述數據，不含任何買賣建議。
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta, timezone

import requests

log = logging.getLogger(__name__)

FOOTER = "僅為數據監控，非投資建議。"


def _rule_label(ev: dict) -> str:
    if ev.get("rule") == "R1":
        return "R1 爆量"
    if ev.get("rule") == "R2":
        chg = ev.get("change_15m_pct") or 0
        return "R2 急漲" if chg >= 0 else "R2 急跌"
    return str(ev.get("rule"))


def _fmt_price(p) -> str:
    if p is None:
        return "—"
    p = float(p)
    if p >= 1:
        s = f"{p:,.4f}"
    else:
        s = f"{p:.10f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def _base_asset(symbol: str, quote: str) -> str:
    return symbol[: -len(quote)] if quote and symbol.endswith(quote) else symbol


def _tz(cfg: dict) -> timezone:
    return timezone(timedelta(hours=float(cfg["notify"]["timezone_offset_hours"])))


def _tz_label(cfg: dict) -> str:
    """例如 "UTC+8"、"UTC-5"、"UTC+5.5"。"""
    return f"UTC{float(cfg['notify']['timezone_offset_hours']):+g}"


def _line(ev: dict, cfg: dict, now_ms: int | None = None) -> str:
    ncfg = cfg["notify"]
    quote = cfg.get("scan", {}).get("quote_asset", "")
    symbol = ev.get("symbol", "?")
    base = _base_asset(symbol, quote)
    url = ncfg["trade_url"].format(base=base, quote=quote, symbol=symbol)
    ts_ms = ev.get("ts_ms")
    if ts_ms:
        hhmm = datetime.fromtimestamp(int(ts_ms) / 1000, tz=timezone.utc).astimezone(_tz(cfg))
        time_s = f"{hhmm:%H:%M}"
    else:
        time_s = "—"
    tag = ""
    if now_ms is not None and ts_ms:
        if now_ms - int(ts_ms) > float(ncfg["backfill_tag_minutes"]) * 60_000:
            tag = "（補掃）"
    chg = ev.get("change_15m_pct")
    chg_s = "—" if chg is None else f"{float(chg):+.2f}%"
    vr = ev.get("vol_ratio")
    vr_s = "—" if vr is None else f"{float(vr):.2f}x"
    return (f"{time_s}{tag}｜**{symbol}**｜{_rule_label(ev)}｜現價 {_fmt_price(ev.get('price'))}"
            f"｜15分漲跌 {chg_s}｜量能倍數 {vr_s}\n<{url}>")


def format_message(events: list[dict], cfg: dict, now_ms: int | None = None) -> str:
    """now_ms：目前時間（毫秒）。有給時，事件時間早於 now_ms 超過 backfill_tag_minutes 的
    那一行會標「（補掃）」，表示是補檢查到的舊視窗、不是剛剛發生的。"""
    ncfg = cfg["notify"]
    max_items = int(ncfg["max_items"])
    max_chars = int(ncfg.get("max_message_chars", 2000))
    tz = _tz(cfg)

    evs = sorted(events, key=lambda e: (e.get("ts_ms", 0), e.get("symbol", ""), e.get("rule", "")))
    latest_ms = max((e.get("ts_ms") or 0) for e in evs) if evs else 0
    when = (datetime.fromtimestamp(latest_ms / 1000, tz=timezone.utc) if latest_ms
            else datetime.now(timezone.utc)).astimezone(tz)
    label = cfg.get("market_label")
    title = f"MEXC {label}異常監控" if label else "MEXC 異常監控"
    header = f"{title}：共 {len(evs)} 筆（{when:%Y-%m-%d %H:%M} {_tz_label(cfg)}）"

    shown = evs[:max_items]
    lines = [_line(e, cfg, now_ms) for e in shown]
    remaining = len(evs) - len(shown)

    def build(ls, rem):
        parts = [header, *ls]
        if rem > 0:
            parts.append(f"另有 {rem} 筆")
        parts.append(FOOTER)
        return "\n".join(parts)

    msg = build(lines, remaining)
    # 超過 Discord 字數上限時，從尾端拿掉項目並併入「另有 N 筆」
    while len(msg) > max_chars and lines:
        lines.pop()
        remaining += 1
        msg = build(lines, remaining)
    if len(msg) > max_chars:
        msg = msg[: max_chars - 1] + "…"
    return msg


ALERT_PREFIX = "⚠️ crypto-radar："


def _print_fallback(msg: str) -> None:
    """沒有 webhook 時把訊息印在畫面上（GitHub Actions 上另印一行黃色警告註記）。"""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # GitHub Actions 註記：讓使用者在執行結果頁面看到黃色警告
        print("::warning::DISCORD_WEBHOOK_URL 未設定，推播只印在 log")
    print("[notify] 未設定 DISCORD_WEBHOOK_URL，訊息改印在畫面上：")
    print(msg)


def _deliver(msg: str, cfg: dict, webhook_url: str | None = None) -> bool:
    """共用的推播流程：取得 webhook（參數或環境變數）→ 沒有就印出 → 有就送出並重試。
    成功回傳 True，其餘回傳 False，不拋例外，也不記錄網址。"""
    url = webhook_url or os.environ.get("DISCORD_WEBHOOK_URL")
    if not url:
        _print_fallback(msg)
        return False
    return _post(url, msg, cfg)


def _post(url: str, msg: str, cfg: dict) -> bool:
    ncfg = cfg["notify"]
    timeout = float(ncfg.get("request_timeout_sec", 10))
    retries = int(ncfg.get("max_retries", 2))
    wait = float(ncfg.get("retry_wait_sec", 2))
    max_wait = float(ncfg["max_retry_wait_sec"])
    payload = {"content": msg, "allowed_mentions": {"parse": []}}  # 不讓訊息觸發任何 @ 提及

    for attempt in range(retries + 1):
        try:
            resp = requests.post(url, json=payload, timeout=timeout)
            if resp.status_code in (200, 204):
                return True
            delay = wait
            if resp.status_code == 429:
                try:
                    delay = float(resp.json().get("retry_after", wait))
                except Exception:
                    delay = wait
            log.warning("Discord 推播失敗：HTTP %s（第 %d 次）", resp.status_code, attempt + 1)
        except requests.RequestException as e:
            # 只記錄錯誤類型，避免例外訊息帶出 webhook 網址
            log.warning("Discord 推播連線錯誤：%s（第 %d 次）", type(e).__name__, attempt + 1)
            delay = wait
        except Exception as e:  # 推播絕不讓主流程中斷
            log.warning("Discord 推播非預期錯誤：%s（第 %d 次）", type(e).__name__, attempt + 1)
            delay = wait
        if attempt < retries:
            time.sleep(max(0.0, min(delay, max_wait)))
    log.error("Discord 推播最終失敗，已放棄。")
    return False


def send(events: list[dict], cfg: dict, webhook_url: str | None = None,
         now_ms: int | None = None) -> bool:
    """推播到 Discord。成功回傳 True；沒事件、沒 webhook 或失敗回傳 False（不拋例外）。"""
    if not events:
        return False
    msg = format_message(events, cfg, now_ms=now_ms)
    return _deliver(msg, cfg, webhook_url)


def send_alert(text: str, cfg: dict, webhook_url: str | None = None) -> bool:
    """運作警示（例如「事件資料檔損壞，回填已停止，需要人工處理」），不是行情事件。
    行為與 send() 相同：webhook 只從參數或環境變數讀取、沒有就印出、會重試、不拋例外。"""
    try:
        max_chars = int(cfg["notify"].get("max_message_chars", 2000))
        msg = f"{ALERT_PREFIX}{text}"
        if len(msg) > max_chars:
            msg = msg[: max_chars - 1] + "…"
        return _deliver(msg, cfg, webhook_url)
    except Exception as e:
        log.error("運作警示推播失敗：%s", type(e).__name__)
        return False
