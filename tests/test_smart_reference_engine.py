"""Unit tests for Phase 1 Reference Engine upgrades in demo-delta-bot."""

from __future__ import annotations

import email.utils
import io
import json
import time
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from core.api_client import DeltaApiClient
from services.order_manager import OrderManager


def test_rate_limit_reset_ms_backoff_and_proxy_bytes() -> None:
    """Verify HTTP 429 parses X-RATE-LIMIT-RESET (ms) and request_private tracks proxy_bytes_used."""
    client = DeltaApiClient("k", "s", "https://cdn-ind.testnet.deltaex.org")
    client.has_proxy = True

    future_ms = str(int((time.time() + 1.5) * 1000))
    err = urllib.error.HTTPError(
        "https://cdn-ind.testnet.deltaex.org/v2/orders",
        429,
        "Too Many Requests",
        {"X-RATE-LIMIT-RESET": future_ms},
        io.BytesIO(b'{"success":false,"error":"rate_limit"}'),
    )
    ok_resp = MagicMock()
    ok_resp.read.return_value = b'{"success":true,"result":{"id":1}}'
    ok_resp.__enter__.return_value = ok_resp
    ok_resp.__exit__.return_value = False

    client.proxy_opener = MagicMock()
    client.proxy_opener.open.side_effect = [err, ok_resp]

    with patch("core.api_client.time.sleep") as mock_sleep:
        res = client.request_private("POST", "/v2/orders", payload={"size": 10})

    assert res["success"] is True
    assert mock_sleep.call_count == 1
    assert 0.5 <= mock_sleep.call_args[0][0] <= 15.0
    assert client.proxy_bytes_used > 450


def test_check_clock_drift_guard() -> None:
    """Verify check_clock_drift passes < 5s and raises RuntimeError >= 5s."""
    client = DeltaApiClient("k", "s", "https://cdn-ind.testnet.deltaex.org")

    ok_hdr = email.utils.formatdate(time.time(), usegmt=True)
    ok_resp = MagicMock()
    ok_resp.headers = {"Date": ok_hdr}
    ok_resp.__enter__.return_value = ok_resp
    ok_resp.__exit__.return_value = False

    stale_hdr = email.utils.formatdate(time.time() - 12.0, usegmt=True)
    stale_resp = MagicMock()
    stale_resp.headers = {"Date": stale_hdr}
    stale_resp.__enter__.return_value = stale_resp
    stale_resp.__exit__.return_value = False

    client.direct_opener = MagicMock()
    client.direct_opener.open.side_effect = [ok_resp, stale_resp]

    assert client.check_clock_drift(5.0) < 5.0
    with pytest.raises(RuntimeError, match="clock drift"):
        client.check_clock_drift(5.0)


def test_dynamic_l1_slicing_single_vs_multi() -> None:
    """Verify 100 lots executes in 1 shot when L1 is deep, and 1000 lots splits <= 500."""
    assert OrderManager.compute_dynamic_slices(100, 1000.0) == [100]
    assert OrderManager.compute_dynamic_slices(1000, 1000.0) == [500, 500]
    assert OrderManager.compute_dynamic_slices(1000, 500.0) == [375, 375, 250]


def test_wait_for_liquid_spread_300s_timeout_skip() -> None:
    """Verify 300s spread guard skips gracefully when book stays illiquid."""
    mock_client = MagicMock()
    mock_client.request.return_value = {
        "success": True,
        "result": {"buy": [{"price": "10", "size": "500"}], "sell": [{"price": "90", "size": "500"}]},
    }
    mgr = OrderManager(mock_client, dry_run=False)
    ok, _, _, _ = mgr.wait_for_liquid_spread(101, max_spread=50.0, timeout_sec=15.0, poll_sec=5.0, sleep_fn=lambda _s: None)
    assert ok is False


def test_two_stage_ioc_topup_and_vwap_mark_price_bracket() -> None:
    """Verify post_only -> IOC -> market_order top-up parity and VWAP mark_price bracket."""
    mock_client = MagicMock()

    def fake_req(method: str, path: str, payload=None):
        if method == "GET" and path.startswith("/v2/l2orderbook/"):
            return {"success": True, "result": {"buy": [{"price": "100.0", "size": "1000"}], "sell": [{"price": "105.0", "size": "1000"}]}}
        if method == "POST" and path == "/v2/orders":
            if payload.get("post_only"):
                return {"success": True, "result": {"id": 1, "state": "open", "unfilled_size": payload["size"]}}
            if payload.get("time_in_force") == "ioc":
                # Fill 60, leave 40 unfilled
                return {"success": True, "result": {"id": 2, "state": "cancelled", "unfilled_size": 40, "average_fill_price": "100.0"}}
            if payload.get("order_type") == "market_order":
                return {"success": True, "result": {"id": 3, "state": "closed", "unfilled_size": 0, "average_fill_price": "95.0"}}
        if method == "GET" and path == "/v2/orders/1":
            return {"success": True, "result": {"id": 1, "state": "cancelled", "unfilled_size": 100}}
        return {"success": True, "result": {}}

    mock_client.request.side_effect = fake_req
    mock_client.check_clock_drift.return_value = 0.5
    mgr = OrderManager(mock_client, sl_multiplier=2.0, dry_run=False)

    ce = {"id": 11, "symbol": "C-BTC-53000-181226", "tick_size": 0.5}
    pe = {"id": 12, "symbol": "P-BTC-43000-181226", "tick_size": 0.5}
    rep = mgr.execute_smart_strangle(ce, pe, size=100, tp_pct=0.50, cooldown_sec=0.0, sleep_fn=lambda _s: None)

    assert rep["success"] is True
    assert rep["slices"] == [100]
    assert rep["ce"]["filled_qty"] == 100
    assert rep["pe"]["filled_qty"] == 100
    # VWAP = (60*100 + 40*95)/100 = 98.0
    assert rep["ce"]["entry_price"] == 98.0
    br_ce = rep["brackets"]["ce"]
    assert br_ce["bracket_stop_trigger_method"] == "mark_price"
    assert br_ce["stop_loss_order"] == {"order_type": "market_order", "stop_price": "196.0"}
    assert br_ce["take_profit_order"] == {"order_type": "limit_order", "stop_price": "49.0", "limit_price": "49.5"}
    json.dumps(br_ce)


def test_audit_csv_and_telegram_report_formatting(tmp_path):
    from services.order_manager import (
        append_demo_trade_audit_csv,
        build_demo_audit_row,
        format_smart_strangle_telegram_report,
    )

    sample_report = {
        "success": True,
        "ce": {"symbol": "C-BTC-96000-181226", "filled_qty": 1000, "entry_price": 150.5, "orders": [{"stage": "POST_ONLY", "filled": 1000}]},
        "pe": {"symbol": "P-BTC-82000-181226", "filled_qty": 1000, "entry_price": 140.0, "orders": [{"stage": "IOC", "filled": 1000}]},
        "brackets": {
            "ce": {"stop_loss_order": {"stop_price": "301.0"}, "take_profit_order": {"stop_price": "75.5"}, "bracket_ok": True},
            "pe": {"stop_loss_order": {"stop_price": "280.0"}, "take_profit_order": {"stop_price": "70.0"}, "bracket_ok": True},
        },
    }
    row = build_demo_audit_row(sample_report, "LIVE", 89000.0, 2048, "EXECUTED", timestamp_ist="2026-12-14T21:00:00+05:30", sleeve_id="S1")
    csv_file = tmp_path / "demo_trade_audit.csv"
    append_demo_trade_audit_csv(csv_file, row)
    content = csv_file.read_text(encoding="utf-8")
    assert "timestamp_ist,sleeve_id,mode,spot_price,ce_symbol" in content
    assert ",S1,LIVE,89000.0,C-BTC-96000-181226,1000,150.5,301.0,75.5,True" in content
    msg = format_smart_strangle_telegram_report(row)
    assert "[S1]" in msg and "1,000" in msg and "1.000 BTC" in msg and "2.00 KB" in msg and "Bracket200OK: `True`" in msg


def test_active_position_skip_guard_prevents_stacking():
    from services.order_manager import OrderManager

    calls = []

    class FakeClient:
        def request(self, method, path, payload=None):
            calls.append((method, path, payload))
            if path == "/v2/positions/margined":
                return {
                    "success": True,
                    "result": [
                        {"product_symbol": "C-BTC-51000-010127", "size": -1000},
                        {"product_symbol": "P-BTC-43000-010127", "size": -1000},
                    ],
                }
            raise AssertionError(f"Unexpected order/l2 call {method} {path}")

    mgr = OrderManager(FakeClient(), sl_multiplier=2.0, dry_run=False)
    rep = mgr.execute_smart_strangle(
        {"id": 101, "symbol": "C-BTC-51000-010127", "tick_size": 0.5},
        {"id": 102, "symbol": "P-BTC-43000-010127", "tick_size": 0.5},
        size=1000,
        sleep_fn=lambda _s: None,
    )
    assert rep["success"] is False
    assert rep["status"] == "SKIPPED_ACTIVE_POSITION"
    assert len(rep["active_positions"]) == 2
    assert calls == [("GET", "/v2/positions/margined", None)]


def test_cost_trail_095_buffer_guard_and_ws_dedup(tmp_path):
    from config.settings import COST_TRAIL_MULTIPLIER
    from services.order_manager import OrderManager
    from ws_sl_tp_watcher import OrderDedupStore, build_ws_auth_payload

    assert abs(COST_TRAIL_MULTIPLIER - 0.95) < 1e-9

    class FakeClient:
        def __init__(self):
            self.calls = []

        def request(self, method, path, payload=None):
            self.calls.append((method, path, payload))
            if method == "POST" and path == "/v2/orders/bracket":
                return {"success": True, "result": {"id": 999, "stop_loss_order": {"id": 999}}}
            return {"success": True, "result": []}

    fc = FakeClient()
    mgr = OrderManager(fc, cost_trail_multiplier=0.95, dry_run=False)
    mgr.notifier = type("N", (), {"send_message": lambda *a, **k: True})()

    # Entry = 1000 -> new SL = 950 -> 0.98*950 = 931. If mark=940 (>=931), must skip!
    skip_res = mgr.trail_surviving_leg_to_cost(
        "CE", {"id": 102, "symbol": "P-BTC-41000", "tick_size": 0.5}, 1000.0, current_mark_price=940.0
    )
    assert skip_res["success"] is False
    assert skip_res["skipped_reason"] == "MARK_PRICE_ABOVE_SAFE_BUFFER"
    assert fc.calls == []

    # If mark=800 (<931), must place new 950.0 SL bracket
    ok_res = mgr.trail_surviving_leg_to_cost(
        "CE", {"id": 102, "symbol": "P-BTC-41000", "tick_size": 0.5}, 1000.0, current_mark_price=800.0
    )
    assert ok_res["success"] is True
    assert ok_res["cost_sl_trigger"] == 950.0

    # WS auth + SQLite dedup
    auth = build_ws_auth_payload("k", "s", timestamp="1700000000")
    assert auth["type"] == "key-auth" and len(auth["payload"]["signature"]) == 64
    dedup = OrderDedupStore(tmp_path / "ws.db")
    assert dedup.mark_if_new("ord1", "S1/S3", "C-BTC-48800", "STOP-LOSS HIT") is True
    assert dedup.mark_if_new("ord1", "S1/S3", "C-BTC-48800", "STOP-LOSS HIT") is False

    from ws_sl_tp_watcher import write_heartbeat_atomic

    hb = tmp_path / "ws_heartbeat.txt"
    write_heartbeat_atomic(hb, ["S1/S3", "S2/S4"], now_epoch=1797360000.0)
    txt = hb.read_text(encoding="utf-8")
    assert txt.startswith("1797360000|") and "S1/S3,S2/S4" in txt
