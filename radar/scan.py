"""一次掃描：抓行情 → 套規則 → 冷卻 → 寫事件 → 推播 → 存狀態。

執行：python -m radar.scan

市場：config.yaml 的 markets 底下列出要掃的市場（現貨 spot、合約 futures）。
每個市場用自己的 API 客戶端、自己的事件資料夾與狀態檔，互不影響；
其中一個市場失敗，另一個照常掃描。

「不漏看」的做法：
- data/state.json 記住上次掃到哪個時間點（last_scan_end_ms）。這次從那裡一路檢查到
  「最近一根已收盤的 5 分鐘 K 線」為止，中間每個滑動 15 分鐘區間都會被判斷一次。
- 個別幣抓 K 線失敗時，把它記在 retry_from，下次從它自己沒掃到的時間點補掃。
- 某個幣最後一根 K 線晚到時，只評估到它實際有的資料，剩下的同樣記進 retry_from。
- 被限流／封鎖、超過時間上限、連續失敗太多次時，停止抓取，沒抓的幣全部記進 retry_from。
- 全市場行情抓不到（例如 MEXC 掛掉）時，程式以錯誤結束、不更新狀態，下次會整段補回來。
- 停機超過 max_lookback_minutes 才會真的放棄一段，並把缺口記在 state 的 gaps 方便研究層知道。
"""

from __future__ import annotations

import copy
import logging
import sys
import time

import yaml

from radar import notify, rules, storage
from radar.backfill import run_backfill
from radar.mexc import MexcBudgetError, MexcClient, MexcError, MexcRateLimitError
from radar.mexc_futures import MexcFuturesClient
from radar.storage import EventsError, StateError

log = logging.getLogger("radar.scan")

MINUTE_MS = 60_000


def load_config(path: str = "config.yaml") -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


KLINE_LIMIT = 1000

MARKET_CLIENTS = {"spot": MexcClient, "futures": MexcFuturesClient}


def market_config(cfg: dict, market: str) -> dict:
    """把 markets.<market> 的設定套到共用設定上，回傳這個市場專用的一份 cfg。

    規則（rules）、冷卻（cooldown）、回填（backfill）等共用設定不變；
    只覆蓋 API 網址、冷門門檻、交易頁連結、資料路徑。
    """
    m = (cfg.get("markets") or {}).get(market) or {}
    c = copy.deepcopy(cfg)
    c["market"] = market
    c["market_label"] = m.get("label", market)
    if "base_url" in m:
        c["mexc"]["base_url"] = m["base_url"]
    if "max_weight_per_run" in m:
        c["mexc"]["max_weight_per_run"] = m["max_weight_per_run"]
    if "min_interval_sec" in m:
        c["mexc"]["min_interval_sec"] = m["min_interval_sec"]
    if "min_quote_volume_24h" in m:
        c["scan"]["min_quote_volume_24h"] = m["min_quote_volume_24h"]
    if "trade_url" in m:
        c["notify"]["trade_url"] = m["trade_url"]
    if "events_dir" in m:
        c["paths"]["events_dir"] = m["events_dir"]
    if "state_file" in m:
        c["paths"]["state_file"] = m["state_file"]
    return c


def enabled_markets(cfg: dict) -> list[str]:
    markets = cfg.get("markets")
    if not markets:  # 舊設定檔沒有 markets：只掃現貨
        return ["spot"]
    out = []
    for name, m in markets.items():
        if name not in MARKET_CLIENTS:
            raise ValueError(f"config markets 裡有不認得的市場 {name!r}；可用：{sorted(MARKET_CLIENTS)}")
        if (m or {}).get("enabled", True):
            out.append(name)
    return out


def validate_config(cfg: dict) -> None:
    """一次請求最多 1000 根 K 線；回補範圍 + 視窗 + 24h 基準必須塞得下，否則拒絕啟動。"""
    s = cfg["scan"]
    need = (s["max_lookback_minutes"] + s["window_minutes"] + s["baseline_hours"] * 60) \
        // s["bar_minutes"] + 1
    if need > KLINE_LIMIT:
        raise ValueError(f"config 設定需要一次抓 {need} 根 K 線，超過上限 {KLINE_LIMIT}；"
                         "請調小 max_lookback_minutes 或 baseline_hours")


def compute_eval_range(state: dict, now_ms: int, cfg: dict) -> tuple[int, int]:
    """回傳這次要檢查的時間範圍 (eval_from_ms, eval_to_ms]。

    eval_to_ms 對齊到 K 線邊界，並先扣掉 close_delay_sec，讓剛收盤的 K 線有時間定案。
    回補超過上限時，被放棄的那段會記進 state["gaps"]。
    """
    s = cfg["scan"]
    bar_ms = s["bar_minutes"] * MINUTE_MS
    eval_to = ((now_ms - int(s["close_delay_sec"] * 1000)) // bar_ms) * bar_ms
    last = state.get("last_scan_end_ms")
    if last is None:
        eval_from = eval_to - s["first_run_lookback_minutes"] * MINUTE_MS
    else:
        eval_from = int(last)
    earliest = eval_to - s["max_lookback_minutes"] * MINUTE_MS
    if eval_from < earliest:
        log.warning("距離上次掃描太久，只往回補 %d 分鐘；%s ~ %s 這段沒有檢查",
                    s["max_lookback_minutes"], rules._ms_to_iso(eval_from), rules._ms_to_iso(earliest))
        state.setdefault("gaps", []).append([eval_from, earliest])
        eval_from = earliest
    return eval_from, eval_to


def select_symbols(usdt_symbols: set[str], tickers: list[dict], cfg: dict) -> list[dict]:
    """依 24 小時成交額篩出要看的幣（只排除太冷門的，不用 24hr 漲跌預先篩，避免漏看）。"""
    s = cfg["scan"]
    picked = [t for t in tickers
              if t["symbol"] in usdt_symbols and t["quote_volume"] >= s["min_quote_volume_24h"]]
    picked.sort(key=lambda t: t["quote_volume"], reverse=True)
    if len(picked) > s["max_symbols"]:
        log.warning("符合條件的幣有 %d 個，超過上限 %d，只看成交額前 %d 名",
                    len(picked), s["max_symbols"], s["max_symbols"])
        picked = picked[: s["max_symbols"]]
    return picked


def run(cfg: dict, now_ms: int | None = None, client: MexcClient | None = None,
        clock=time.monotonic) -> int:
    validate_config(cfg)
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    s = cfg["scan"]
    paths = cfg["paths"]
    bar_ms = s["bar_minutes"] * MINUTE_MS
    window_ms = s["window_minutes"] * MINUTE_MS
    baseline_ms = s["baseline_hours"] * 60 * MINUTE_MS
    started = clock()

    state = storage.load_state(paths["state_file"])  # 壞檔會丟 StateError，不默默重置
    retry_from: dict = dict(state.get("retry_from") or {})
    eval_from, eval_to = compute_eval_range(state, now_ms, cfg)
    if eval_from >= eval_to and not retry_from:
        log.info("距離上次掃描還不到一根 K 線，這次不用檢查")
        return 0
    earliest = eval_to - s["max_lookback_minutes"] * MINUTE_MS

    market = cfg.get("market", "spot")
    client = client or MARKET_CLIENTS[market](cfg["mexc"])
    # 這兩個抓不到就直接失敗（不更新狀態），下次整段補掃
    usdt = client.get_usdt_symbols()
    if not usdt:
        raise MexcError("exchangeInfo 沒有任何上線中的 USDT 交易對，格式可能變了")
    tickers = client.get_ticker_24hr()
    selected = select_symbols(usdt, tickers, cfg)
    dropped = set(retry_from) - {t["symbol"] for t in selected}
    if dropped:
        log.warning("這些幣上次沒掃完，但這次不在名單內（成交額不足或下架），放棄補掃：%s",
                    ", ".join(sorted(dropped)))
    log.info("[%s] 檢查範圍 %s ~ %s，共 %d 個幣", cfg.get("market_label", market),
             rules._ms_to_iso(eval_from), rules._ms_to_iso(eval_to), len(selected))

    all_triggers: list[dict] = []
    new_retry: dict = {}
    failed = 0
    consecutive_fail = 0
    stop_reason = None
    hard_stop = False  # 被限流／封鎖或權重用完：這次不再打任何請求（含回填）
    for t in selected:
        sym = t["symbol"]
        sym_from = max(min(int(retry_from.get(sym, eval_from)), eval_from), earliest)
        if stop_reason is None and clock() - started > s["deadline_sec"]:
            stop_reason = f"超過時間上限 {s['deadline_sec']} 秒"
        if stop_reason is not None:
            new_retry[sym] = sym_from
            continue
        start = sym_from - window_ms - baseline_ms
        n_bars = (eval_to - start) // bar_ms + 1
        try:
            klines = client.get_klines(sym, s["kline_interval"], start, eval_to - 1, limit=n_bars)
        except (MexcBudgetError, MexcRateLimitError) as e:
            stop_reason = f"{type(e).__name__}: {e}"
            hard_stop = True
            new_retry[sym] = sym_from
            continue
        except Exception as e:  # 單一幣出錯不拖垮整次掃描
            log.warning("%s 抓 K 線失敗，下次補掃：%s", sym, e)
            failed += 1
            consecutive_fail += 1
            new_retry[sym] = sym_from
            if consecutive_fail >= s["max_consecutive_failures"]:
                stop_reason = f"連續 {consecutive_fail} 個幣失敗"
            continue
        consecutive_fail = 0
        closed = [k for k in klines if k["open_time"] + bar_ms <= eval_to]
        # 只評估到實際拿到的最後一根 K 線；之後的區間（例如 K 線晚到）下次補
        covered_to = (closed[-1]["open_time"] + bar_ms) if closed else sym_from
        covered_to = min(covered_to, eval_to)
        if covered_to < eval_to:
            new_retry[sym] = max(sym_from, covered_to)
        if covered_to > sym_from:
            found = rules.find_triggers(sym, closed, sym_from, covered_to, t["quote_volume"], cfg)
            for e in found:
                # 研究用：偵測當下的時間與價格（使用者最早能看到訊號的時點），
                # 與事件發生時間 ts_ms 的差距 = 偵測延遲（排程延遲、補掃都會讓它變大）
                e["detected_at_ms"] = now_ms
                e["price_at_detect"] = closed[-1]["close"]
                e["detect_delay_min"] = round((now_ms - e["ts_ms"]) / MINUTE_MS, 1)
                e["market"] = market
            all_triggers.extend(found)

    if stop_reason:
        log.error("停止抓取（%s），%d 個幣留到下次補掃", stop_reason,
                  sum(1 for t in selected if t["symbol"] in new_retry))

    all_triggers.sort(key=lambda e: (e["ts_ms"], e["symbol"], e["rule"]))
    kept, cooldowns = rules.apply_cooldown(all_triggers, state.get("cooldowns") or {}, cfg)
    cooldowns = rules.prune_cooldowns(cooldowns, eval_to, cfg)
    kept_ids = {e["id"] for e in kept}
    for e in all_triggers:  # 冷卻中的也記錄（研究層需要），只是不推播
        e["notified"] = e["id"] in kept_ids

    storage.append_events(all_triggers, paths["events_dir"])
    state["last_scan_end_ms"] = max(eval_to, int(state.get("last_scan_end_ms") or 0))
    state["cooldowns"] = cooldowns
    state["retry_from"] = new_retry
    storage.save_state(paths["state_file"], state)

    log.info("觸發 %d 筆（推播 %d 筆），K 線失敗 %d 個幣，待補掃 %d 個幣",
             len(all_triggers), len(kept), failed, len(new_retry))
    # 先推播（不讓回填拖慢通知），再回填
    notify.send(kept, cfg, now_ms=now_ms)

    # 回填舊事件的 1h/4h/24h 後續價格；有自己的時間上限，失敗不影響這次掃描結果
    if hard_stop or stop_reason:
        log.warning("掃描中途停止（%s），這次跳過回填", stop_reason)
    else:
        bf_started = clock()
        bf_budget = cfg["backfill"]["time_budget_sec"]
        try:
            stats = run_backfill(client, cfg, now_ms, eval_to,
                                 should_stop=lambda: clock() - bf_started > bf_budget)
            log.info("回填：填入 %d、無法回填 %d、待補 %d（%d 個幣）%s",
                     stats["filled"], stats["missing"], stats["pending"], stats["symbols"],
                     f"，中途停止：{stats['stopped']}" if stats.get("stopped") else "")
        except EventsError as e:
            log.error("事件檔損壞，回填停止：%s", e)
            notify.send_alert(f"事件資料檔損壞，回填已停止，需要人工處理（{e}）", cfg)
        except Exception as e:
            log.exception("回填失敗，這次略過（掃描結果照常保存）：%s", e)

    log.info("本次用掉權重約 %d（%d 個請求）", client.weight_used,
             getattr(client, "request_count", 0))
    return len(kept)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    rc = 0
    for market in enabled_markets(cfg):
        mcfg = market_config(cfg, market)
        label = mcfg["market_label"]
        try:
            run(mcfg)
        except StateError as e:
            log.error("[%s] %s 損壞，請人工檢查或刪除後再跑：%s", label, mcfg["paths"]["state_file"], e)
            rc = 1
        except Exception as e:  # MEXC 掛掉等：狀態不更新，下次整段補掃；不影響其他市場
            log.exception("[%s] 這次掃描失敗，狀態不更新，下次會補掃：%s", label, e)
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
