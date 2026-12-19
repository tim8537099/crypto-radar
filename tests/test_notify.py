from pathlib import Path
from unittest import mock

import requests
import yaml

from radar import notify

ROOT = Path(__file__).resolve().parents[1]
CFG = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
TS = 1_766_000_100_000

FORBIDDEN = ["買進", "賣出", "建議", "做多", "做空", "進場", "出場"]


def ev(i, rule="R1", chg=3.5, vr=7.25):
    return {"id": f"C{i}USDT-{rule}-{TS + i}", "ts_ms": TS + i, "ts_utc": "x", "symbol": f"C{i}USDT",
            "rule": rule, "price": 0.01234, "change_15m_pct": chg, "quote_vol_15m": 30000.0,
            "vol_ratio": vr, "quote_vol_24h": 500000.0}


def test_format_basic():
    # TS = 2025-12-17T19:35:00.100Z → 台北 03:35
    msg = notify.format_message([ev(1), ev(2, "R2", -9.1, None), ev(3, "R2", 8.4, 1.2)], CFG)
    assert "共 3 筆" in msg
    assert "UTC+8" in msg
    assert "R1 爆量" in msg and "R2 急跌" in msg and "R2 急漲" in msg
    assert "+3.50%" in msg and "-9.10%" in msg
    assert "7.25x" in msg and "—" in msg
    assert "https://www.mexc.com/exchange/C1_USDT" in msg
    assert "03:35｜**C1USDT**" in msg
    assert "補掃" not in msg  # 沒給 now_ms 就不標
    assert "另有" not in msg
    assert msg.rstrip().endswith("僅為數據監控，非投資建議。")
    for w in FORBIDDEN:
        assert w not in msg.replace("非投資建議", "")


def test_format_more_than_max():
    msg = notify.format_message([ev(i) for i in range(13)], CFG)
    assert "另有 3 筆" in msg
    assert "C9USDT" in msg and "C10USDT" not in msg
    assert len(msg) <= CFG["notify"]["max_message_chars"]


def test_format_respects_char_limit():
    import copy
    cfg = copy.deepcopy(CFG)
    cfg["notify"]["max_message_chars"] = 400
    msg = notify.format_message([ev(i) for i in range(10)], cfg)
    assert len(msg) <= 400
    assert "另有" in msg


def test_no_events_sends_nothing():
    with mock.patch.object(notify.requests, "post") as post:
        assert notify.send([], CFG, webhook_url="https://example.invalid/hook") is False
        post.assert_not_called()


def test_no_webhook_prints(monkeypatch, capsys):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with mock.patch.object(notify.requests, "post") as post:
        assert notify.send([ev(1)], CFG) is False
        post.assert_not_called()
    out = capsys.readouterr().out
    assert "C1USDT" in out


def test_webhook_success_from_env(monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://example.invalid/hook")
    resp = mock.Mock(status_code=204)
    with mock.patch.object(notify.requests, "post", return_value=resp) as post:
        assert notify.send([ev(1)], CFG) is True
    args, kwargs = post.call_args
    assert args[0] == "https://example.invalid/hook"
    assert "C1USDT" in kwargs["json"]["content"]
    assert kwargs["timeout"] == CFG["notify"]["request_timeout_sec"]


def test_webhook_retry_then_fail(monkeypatch, caplog):
    url = "https://example.invalid/secret-hook"
    monkeypatch.setattr(notify.time, "sleep", lambda s: None)
    r429 = mock.Mock(status_code=429)
    r429.json.return_value = {"retry_after": 0.01}
    side = [r429, requests.ConnectionError(url), mock.Mock(status_code=500)]
    with mock.patch.object(notify.requests, "post", side_effect=side) as post:
        assert notify.send([ev(1)], CFG, webhook_url=url) is False
    assert post.call_count == CFG["notify"]["max_retries"] + 1
    assert url not in caplog.text


def test_webhook_retry_then_success(monkeypatch):
    monkeypatch.setattr(notify.time, "sleep", lambda s: None)
    side = [mock.Mock(status_code=500), mock.Mock(status_code=200)]
    with mock.patch.object(notify.requests, "post", side_effect=side):
        assert notify.send([ev(1)], CFG, webhook_url="https://example.invalid/h") is True


def test_backfill_tag():
    lim = CFG["notify"]["backfill_tag_minutes"] * 60_000
    now = TS + 3 * lim
    old = ev(1)
    old["ts_ms"] = now - lim - 1   # 超過門檻 → 標補掃
    fresh = ev(2)
    fresh["ts_ms"] = now - lim     # 剛好等於門檻 → 不標
    msg = notify.format_message([old, fresh], CFG, now_ms=now)
    lines = msg.splitlines()
    l1 = next(x for x in lines if "C1USDT" in x)
    l2 = next(x for x in lines if "C2USDT" in x)
    assert "（補掃）" in l1
    assert "（補掃）" not in l2


def test_send_passes_now_ms(monkeypatch, capsys):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    now = TS + 10 * 60 * 60_000
    notify.send([ev(1)], CFG, now_ms=now)
    assert "（補掃）" in capsys.readouterr().out


def test_tz_label_negative_and_fraction():
    import copy
    cfg = copy.deepcopy(CFG)
    cfg["notify"]["timezone_offset_hours"] = -5
    msg = notify.format_message([ev(1)], cfg)
    assert "UTC-5" in msg and "UTC+-5" not in msg
    assert "14:35｜" in msg  # 19:35 UTC → 14:35 UTC-5
    cfg["notify"]["timezone_offset_hours"] = 5.5
    assert "UTC+5.5" in notify.format_message([ev(1)], cfg)


def test_trade_url_uses_quote_asset():
    import copy
    cfg = copy.deepcopy(CFG)
    cfg["scan"]["quote_asset"] = "USDC"
    e = ev(1)
    e["symbol"] = "ABCUSDC"
    msg = notify.format_message([e], cfg)
    assert "https://www.mexc.com/exchange/ABC_USDC" in msg


def test_payload_disables_mentions(monkeypatch):
    resp = mock.Mock(status_code=204)
    with mock.patch.object(notify.requests, "post", return_value=resp) as post:
        assert notify.send([ev(1)], CFG, webhook_url="https://example.invalid/h") is True
    assert post.call_args.kwargs["json"]["allowed_mentions"] == {"parse": []}


def test_retry_after_capped(monkeypatch):
    sleeps = []
    monkeypatch.setattr(notify.time, "sleep", lambda s: sleeps.append(s))
    r429 = mock.Mock(status_code=429)
    r429.json.return_value = {"retry_after": 99999}
    side = [r429, mock.Mock(status_code=204)]
    with mock.patch.object(notify.requests, "post", side_effect=side):
        assert notify.send([ev(1)], CFG, webhook_url="https://example.invalid/h") is True
    assert sleeps == [CFG["notify"]["max_retry_wait_sec"]]


def test_retry_after_small_respected(monkeypatch):
    sleeps = []
    monkeypatch.setattr(notify.time, "sleep", lambda s: sleeps.append(s))
    r429 = mock.Mock(status_code=429)
    r429.json.return_value = {"retry_after": 1.5}
    with mock.patch.object(notify.requests, "post", side_effect=[r429, mock.Mock(status_code=204)]):
        assert notify.send([ev(1)], CFG, webhook_url="https://example.invalid/h") is True
    assert sleeps == [1.5]


def test_no_webhook_on_github_actions_prints_warning(monkeypatch, capsys):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert notify.send([ev(1)], CFG) is False
    out = capsys.readouterr().out
    assert "::warning::DISCORD_WEBHOOK_URL 未設定，推播只印在 log" in out
    assert "C1USDT" in out


def test_no_webhook_locally_no_warning(monkeypatch, capsys):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    notify.send([ev(1)], CFG)
    assert "::warning::" not in capsys.readouterr().out


# ---- send_alert：運作警示 ----

ALERT = "事件資料檔損壞，回填已停止，需要人工處理"


def test_alert_success_prefix_and_payload(monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://example.invalid/hook")
    with mock.patch.object(notify.requests, "post", return_value=mock.Mock(status_code=204)) as post:
        assert notify.send_alert(ALERT, CFG) is True
    args, kwargs = post.call_args
    assert args[0] == "https://example.invalid/hook"
    assert kwargs["json"]["content"] == "⚠️ crypto-radar：" + ALERT
    assert kwargs["json"]["allowed_mentions"] == {"parse": []}
    assert kwargs["timeout"] == CFG["notify"]["request_timeout_sec"]


def test_alert_explicit_url_overrides_env(monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://example.invalid/env")
    with mock.patch.object(notify.requests, "post", return_value=mock.Mock(status_code=200)) as post:
        assert notify.send_alert(ALERT, CFG, webhook_url="https://example.invalid/arg") is True
    assert post.call_args.args[0] == "https://example.invalid/arg"


def test_alert_no_webhook_prints_locally(monkeypatch, capsys):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with mock.patch.object(notify.requests, "post") as post:
        assert notify.send_alert(ALERT, CFG) is False
        post.assert_not_called()
    out = capsys.readouterr().out
    assert "⚠️ crypto-radar：" + ALERT in out
    assert "::warning::" not in out


def test_alert_no_webhook_on_github_actions(monkeypatch, capsys):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert notify.send_alert(ALERT, CFG) is False
    out = capsys.readouterr().out
    assert "::warning::DISCORD_WEBHOOK_URL 未設定，推播只印在 log" in out
    assert ALERT in out


def test_alert_retries_then_fails_without_leaking_url(monkeypatch, caplog):
    url = "https://example.invalid/secret-hook"
    monkeypatch.setattr(notify.time, "sleep", lambda s: None)
    r429 = mock.Mock(status_code=429)
    r429.json.return_value = {"retry_after": 0.01}
    side = [r429, requests.ConnectionError(url), mock.Mock(status_code=500)]
    with mock.patch.object(notify.requests, "post", side_effect=side) as post:
        assert notify.send_alert(ALERT, CFG, webhook_url=url) is False
    assert post.call_count == CFG["notify"]["max_retries"] + 1
    assert url not in caplog.text


def test_alert_retry_then_success(monkeypatch):
    monkeypatch.setattr(notify.time, "sleep", lambda s: None)
    side = [mock.Mock(status_code=500), mock.Mock(status_code=204)]
    with mock.patch.object(notify.requests, "post", side_effect=side):
        assert notify.send_alert(ALERT, CFG, webhook_url="https://example.invalid/h") is True


def test_alert_never_raises(monkeypatch, caplog):
    url = "https://example.invalid/secret-hook"
    monkeypatch.setattr(notify.time, "sleep", lambda s: None)
    with mock.patch.object(notify.requests, "post", side_effect=ValueError(url)):
        assert notify.send_alert(ALERT, CFG, webhook_url=url) is False
    assert url not in caplog.text
    # 設定缺欄位也不拋例外
    assert notify.send_alert(ALERT, {}, webhook_url=url) is False


def test_alert_truncated_to_char_limit(monkeypatch):
    sent = {}
    def fake_post(url, json, timeout):
        sent.update(json)
        return mock.Mock(status_code=204)
    monkeypatch.setattr(notify.requests, "post", fake_post)
    assert notify.send_alert("x" * 5000, CFG, webhook_url="https://example.invalid/h") is True
    assert len(sent["content"]) <= CFG["notify"]["max_message_chars"]
    assert sent["content"].startswith("⚠️ crypto-radar：")


def test_alert_shares_post_helper_with_send(monkeypatch):
    calls = []
    monkeypatch.setattr(notify, "_post", lambda url, msg, cfg: calls.append(msg) or True)
    assert notify.send_alert(ALERT, CFG, webhook_url="https://example.invalid/h") is True
    assert notify.send([ev(1)], CFG, webhook_url="https://example.invalid/h") is True
    assert len(calls) == 2


def test_backfill_config_has_budget_and_breaker():
    b = CFG["backfill"]
    assert b["time_budget_sec"] == 120
    assert b["max_consecutive_failures"] == 5
