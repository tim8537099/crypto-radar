import json
import os

import pytest

from radar.storage import StateError, append_events, load_state, save_state

DEFAULT = {"last_scan_end_ms": None, "cooldowns": {}, "retry_from": {}, "gaps": []}


def test_load_missing(tmp_path):
    assert load_state(str(tmp_path / "nope.json")) == DEFAULT


@pytest.mark.parametrize("content", [
    "{not json",
    "",
    "[1, 2]",
    '{"cooldowns": []}',
    '{"retry_from": "x"}',
    '{"gaps": {}}',
    '{"last_scan_end_ms": "123"}',
])
def test_load_corrupt_raises(tmp_path, content):
    p = tmp_path / "s.json"
    p.write_text(content, encoding="utf-8")
    with pytest.raises(StateError):
        load_state(str(p))
    assert p.read_text(encoding="utf-8") == content  # 不會被覆寫


def test_load_old_state_fills_defaults(tmp_path):
    p = tmp_path / "s.json"
    p.write_text('{"last_scan_end_ms": 5, "cooldowns": {"A|R1": 1}}', encoding="utf-8")
    assert load_state(str(p)) == dict(DEFAULT, last_scan_end_ms=5, cooldowns={"A|R1": 1})


def test_save_load_roundtrip(tmp_path):
    p = tmp_path / "sub" / "state.json"
    st = {"last_scan_end_ms": 123, "cooldowns": {"BTCUSDT|R1": 456},
          "retry_from": {"ETHUSDT": 100}, "gaps": [[1, 2]]}
    save_state(str(p), st)
    assert load_state(str(p)) == st
    text = p.read_text(encoding="utf-8")
    assert text == json.dumps(st, sort_keys=True, indent=2) + "\n"
    assert [f for f in os.listdir(p.parent) if f.endswith(".tmp")] == []


def test_append_events_by_month(tmp_path):
    d = tmp_path / "events"
    append_events([
        {"id": "a", "ts_utc": "2026-11-30T23:45:00Z", "symbol": "幣USDT"},
        {"id": "b", "ts_utc": "2026-12-19T03:15:00Z", "symbol": "BTCUSDT"},
    ], str(d))
    append_events([{"id": "c", "ts_utc": "2026-12-19T04:00:00Z", "symbol": "ETHUSDT"}], str(d))
    nov = (d / "2026-11.jsonl").read_text(encoding="utf-8").splitlines()
    dec = (d / "2026-12.jsonl").read_text(encoding="utf-8").splitlines()
    assert "幣USDT" in nov[0]
    assert [json.loads(x)["id"] for x in dec] == ["b", "c"]


def test_append_empty_noop(tmp_path):
    append_events([], str(tmp_path / "e"))
    assert not (tmp_path / "e").exists()


def test_append_events_fixes_missing_trailing_newline(tmp_path):
    d = tmp_path / "events"
    d.mkdir()
    (d / "2026-12.jsonl").write_text('{"id": "a"}', encoding="utf-8")  # 沒有結尾換行
    append_events([{"id": "b", "ts_utc": "2026-12-19T04:00:00Z"}], str(d))
    lines = (d / "2026-12.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(x)["id"] for x in lines] == ["a", "b"]
