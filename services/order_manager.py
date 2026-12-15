from __future__ import annotations

import csv
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from config.settings import COST_TRAIL_MULTIPLIER, DRY_RUN, SL_MULTIPLIER, TARGET_LOTS
from services.notifier import TelegramNotifier

IST = timezone(timedelta(hours=5, minutes=30))

AUDIT_CSV_COLUMNS = [
    "timestamp_ist",
    "sleeve_id",
    "mode",
    "spot_price",
    "ce_symbol",
    "ce_filled_lots",
    "ce_vwap_fill",
    "ce_sl",
    "ce_tp",
    "ce_bracket_ok",
    "pe_symbol",
    "pe_filled_lots",
    "pe_vwap_fill",
    "pe_sl",
    "pe_tp",
    "pe_bracket_ok",
    "fill_stages",
    "proxy_bytes_used",
    "status",
]


def _summarize_leg_stages(orders: list[dict[str, Any]]) -> str:
    """Summarize filled quantity per execution stage for a leg."""
    counts: dict[str, int] = {}
    for o in orders or []:
        st = str(o.get("stage") or "UNK")
        counts[st] = counts.get(st, 0) + int(o.get("filled") or 0)
    return ",".join(f"{k}:{v}" for k, v in counts.items()) if counts else "NONE"


def build_demo_audit_row(
    report: dict[str, Any] | None,
    mode: str,
    spot_price: float,
    proxy_bytes_used: int,
    status: str,
    timestamp_ist: str | None = None,
    sleeve_id: str = "S2",
) -> dict[str, Any]:
    """Build a structured 19-column audit row from execute_smart_strangle() output or failure."""
    rep = report or {}
    ce = rep.get("ce") or {}
    pe = rep.get("pe") or {}
    brackets = rep.get("brackets") or {}
    ce_br = brackets.get("ce") or {}
    pe_br = brackets.get("pe") or {}

    ts = timestamp_ist or datetime.now(IST).isoformat()
    ce_stages = _summarize_leg_stages(ce.get("orders") or [])
    pe_stages = _summarize_leg_stages(pe.get("orders") or [])

    return {
        "timestamp_ist": ts,
        "sleeve_id": sleeve_id,
        "mode": mode,
        "spot_price": round(float(spot_price or 0.0), 2),
        "ce_symbol": ce.get("symbol") or "",
        "ce_filled_lots": int(ce.get("filled_qty") or 0),
        "ce_vwap_fill": float(ce.get("entry_price") or 0.0),
        "ce_sl": (ce_br.get("stop_loss_order") or {}).get("stop_price") or "",
        "ce_tp": (ce_br.get("take_profit_order") or {}).get("stop_price") or "",
        "ce_bracket_ok": bool(ce_br.get("bracket_ok", False)),
        "pe_symbol": pe.get("symbol") or "",
        "pe_filled_lots": int(pe.get("filled_qty") or 0),
        "pe_vwap_fill": float(pe.get("entry_price") or 0.0),
        "pe_sl": (pe_br.get("stop_loss_order") or {}).get("stop_price") or "",
        "pe_tp": (pe_br.get("take_profit_order") or {}).get("stop_price") or "",
        "pe_bracket_ok": bool(pe_br.get("bracket_ok", False)),
        "fill_stages": f"CE[{ce_stages}];PE[{pe_stages}]",
        "proxy_bytes_used": int(proxy_bytes_used or 0),
        "status": status,
    }


def append_demo_trade_audit_csv(csv_path: str | Path, row: dict[str, Any]) -> None:
    """Append a structured audit row to logs/demo_trade_audit.csv."""
    path = Path(csv_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=AUDIT_CSV_COLUMNS)
        if write_header:
            writer.writeheader()
        writer.writerow({k: row.get(k, "") for k in AUDIT_CSV_COLUMNS})


def format_smart_strangle_telegram_report(row: dict[str, Any]) -> str:
    """Format a complete Telegram Markdown trade/status report from an audit row."""
    ce_lots = int(row.get("ce_filled_lots") or 0)
    pe_lots = int(row.get("pe_filled_lots") or 0)
    proxy_kb = float(row.get("proxy_bytes_used") or 0) / 1024.0
    is_ok = str(row.get("status", "")).upper() in {"EXECUTED", "DRY_RUN_OK"}
    icon = "✅" if is_ok else "🚨"
    sleeve = str(row.get("sleeve_id") or "S2")
    return (
        f"{icon} *[{sleeve}] DEMO DELTA BOT ({row.get('mode')}) — {row.get('status')}*\n"
        f"🕒 IST: `{row.get('timestamp_ist')}`\n"
        f"📈 Spot: `${row.get('spot_price')}`\n"
        f"• *CE:* `{row.get('ce_symbol')}` | Lots: `{ce_lots:,}` (`{ce_lots * 0.001:.3f} BTC`)\n"
        f"  VWAP: `${row.get('ce_vwap_fill')}` | SL: `{row.get('ce_sl')}` | TP: `{row.get('ce_tp')}` | Bracket200OK: `{row.get('ce_bracket_ok')}`\n"
        f"• *PE:* `{row.get('pe_symbol')}` | Lots: `{pe_lots:,}` (`{pe_lots * 0.001:.3f} BTC`)\n"
        f"  VWAP: `${row.get('pe_vwap_fill')}` | SL: `{row.get('pe_sl')}` | TP: `{row.get('pe_tp')}` | Bracket200OK: `{row.get('pe_bracket_ok')}`\n"
        f"• Stages: `{row.get('fill_stages')}`\n"
        f"• Proxy Used: `{proxy_kb:.2f} KB` (`{row.get('proxy_bytes_used')} B`)"
    )


class OrderManager:
    def __init__(
        self,
        api_client,
        default_leverage: int = 40,
        sl_multiplier: float | None = None,
        cost_trail_multiplier: float | None = None,
        dry_run: bool | None = None,
    ):
        self.client = api_client
        self.notifier = TelegramNotifier()
        self.default_leverage = default_leverage
        self.sl_multiplier = sl_multiplier if sl_multiplier is not None else SL_MULTIPLIER
        self.cost_trail_multiplier = (
            cost_trail_multiplier if cost_trail_multiplier is not None else COST_TRAIL_MULTIPLIER
        )
        self.dry_run = dry_run if dry_run is not None else DRY_RUN

    def set_leverage(self, product_id: int, leverage: int = 40) -> bool:
        """
        Sets order leverage for a specific product on Delta Exchange.
        Handles portfolio margin mode (where contract-level leverage is unsupported) gracefully.
        """
        payload = {"leverage": str(leverage)}
        # Try standard Delta product-specific leverage endpoint first
        resp = self.client.request("POST", f"/v2/products/{product_id}/orders/leverage", payload=payload)

        # Fallback to general orders/leverage endpoint if 404
        if not resp or resp.get("http_code") == 404 or resp.get("error") == "Not Found":
            resp = self.client.request(
                "POST",
                "/v2/orders/leverage",
                payload={"product_id": product_id, "leverage": str(leverage)},
            )

        if resp and resp.get("success"):
            print(f"[LEVERAGE] Product {product_id} leverage configured to {leverage}x ✅")
            return True

        # Check if portfolio margin mode is active (contract-level leverage is dynamically managed)
        err = resp.get("error", {}) if resp else {}
        err_code = err.get("code") if isinstance(err, dict) else str(err)
        if err_code == "unsupported":
            print(f"[LEVERAGE] Product {product_id} Portfolio Margin active (leverage managed dynamically) ✅")
            return True

        print(f"[LEVERAGE WARN] Could not set leverage for {product_id}: {resp}")
        return False

    def execute_strangle_with_dual_verification(
        self,
        ce_info: dict[str, Any],
        pe_info: dict[str, Any],
        size: int = 1,
        fill_delay_sec: int | None = None,
    ) -> dict[str, Any]:
        """
        0. Sets 40x leverage on CE and PE products.
        1. Executes CE and PE Market Sell orders with immediate cancellation audit.
        2. Pauses 10s for matching engine settlement.
        3. Fetches real positions table; triggers atomic rollback if asymmetric fill.
        4. Attaches 100% pure market stop bracket orders (2.0x entry price) with 3-attempt retry loop.
        5. Pauses 10s for stop orderbook registration.
        6. Verifies bracket orders in open orderbook (/v2/orders?state=open).
        7. Sends confirmed Telegram execution alert.
        """
        report: dict[str, Any] = {
            "ce": {"product_id": ce_info["id"], "symbol": ce_info["symbol"]},
            "pe": {"product_id": pe_info["id"], "symbol": pe_info["symbol"]},
            "ce_info": ce_info,
            "pe_info": pe_info,
            "size": size,
            "fill_delay_sec": fill_delay_sec,
            "target_lots": ce_info.get("target_lots", TARGET_LOTS),
            "sizing_msg": ce_info.get("sizing_msg", f"{size} lots"),
            "success": False,
        }

        # ------------------------------------------------------------------
        # DRY-RUN SIMULATION INTERCEPTION
        # ------------------------------------------------------------------
        if self.dry_run:
            print("\n==================================================")
            print(f">>> [DRY RUN SIMULATION] SIMULATING {self.default_leverage}X LEVERAGE & MARKET SELL <<<")
            print("==================================================")
            ce_tick = float(ce_info.get("tick_size") or 0.1)
            pe_tick = float(pe_info.get("tick_size") or 0.1)

            ce_entry = float(ce_info.get("best_bid") or ce_info.get("mark_price") or 0.0)
            pe_entry = float(pe_info.get("best_bid") or pe_info.get("mark_price") or 0.0)

            ce_sl_trigger = self._round_to_tick_size(ce_entry * self.sl_multiplier, ce_tick)
            pe_sl_trigger = self._round_to_tick_size(pe_entry * self.sl_multiplier, pe_tick)

            report["ce"]["entry_price"] = ce_entry
            report["pe"]["entry_price"] = pe_entry
            report["ce"]["sl_trigger"] = ce_sl_trigger
            report["pe"]["sl_trigger"] = pe_sl_trigger
            report["ce"]["sl_order_id"] = 999901
            report["pe"]["sl_order_id"] = 999902
            report["ce"]["sl_verified"] = True
            report["pe"]["sl_verified"] = True
            report["ce"]["tick_size"] = ce_tick
            report["pe"]["tick_size"] = pe_tick
            report["ce"]["sl_mode"] = "100_PERCENT"
            report["pe"]["sl_mode"] = "100_PERCENT"
            report["strategy"] = "COMBO_A"
            report["trail_status"] = "ARMED"
            report["success"] = True

            print(f"[*] [DRY RUN] CE Simulated Entry: {ce_entry} USD | SL: {ce_sl_trigger} USD")
            print(f"[*] [DRY RUN] PE Simulated Entry: {pe_entry} USD | SL: {pe_sl_trigger} USD")
            print(">>> [DRY RUN] DISPATCHING TELEGRAM ENTRY REPORT <<<")
            self._send_final_notification(report)
            return report

        # ------------------------------------------------------------------
        # STEP 0: CONFIGURE 40X LEVERAGE
        # ------------------------------------------------------------------
        print("\n==================================================")
        print(f">>> STEP 0: CONFIGURING {self.default_leverage}X LEVERAGE <<<")
        print("==================================================")
        self.set_leverage(ce_info["id"], self.default_leverage)
        self.set_leverage(pe_info["id"], self.default_leverage)

        # ------------------------------------------------------------------
        # STEP 1: EXECUTING MARKET SELL (ENTRY ORDERS)
        # ------------------------------------------------------------------
        print("\n==================================================")
        print(">>> STEP 1: EXECUTING MARKET SELL (ENTRY ORDERS) <<<")
        print("==================================================")

        ce_sell_res = self._market_sell(ce_info["id"], size, "CE", ce_info["symbol"])
        if not ce_sell_res:
            err_msg = (
                "❌ [ABORT] CE Sell rejected or cancelled by exchange. Strategy stopped safely (No positions open)."
            )
            print(err_msg)
            self.notifier.send_message(f"🚨 *DELTA BOT ALERT*\n{err_msg}")
            return report

        pe_sell_res = self._market_sell(pe_info["id"], size, "PE", pe_info["symbol"])
        if not pe_sell_res:
            err_msg = (
                "🚨 *[CRITICAL ALERT] PE Sell failed after CE filled!*\n"
                f"Contract `{ce_info['symbol']}` is left naked short.\n"
                "⚡ Triggering ATOMIC ROLLBACK (Closing naked CE immediately)..."
            )
            print(f"\n{err_msg}")
            self.notifier.send_message(err_msg)
            self._rollback_leg(ce_info, size, "CE")
            return report

        # ------------------------------------------------------------------
        # 10 SECOND REST (Exchange Engine Settlement)
        # ------------------------------------------------------------------
        print("\n[WAIT] 10 second ruk rahe hain taaki exchange par positions settle ho sakein...")
        for sec in range(10, 0, -1):
            print(f" -> Position sync in {sec}s...", end="\r")
            time.sleep(1)
        print("\n[SYNC] 10 second poore hue! Ab positions fetch ki ja rahi hain.\n")

        # ------------------------------------------------------------------
        # STEP 2: FETCH REAL ENTRY PRICES FROM POSITIONS
        # ------------------------------------------------------------------
        print(">>> STEP 2: FETCHING REAL POSITIONS DATA <<<")
        positions = self._get_open_positions()

        ce_pos = self._find_position(positions, ce_info["id"])
        pe_pos = self._find_position(positions, pe_info["id"])

        # Asymmetric fill check
        if not ce_pos and not pe_pos:
            err_msg = "[ERROR] Neither position found in positions table! Market orders likely cancelled."
            print(err_msg)
            self.notifier.send_message(f"⚠️ *DELTA BOT ERROR*\n{err_msg}")
            return report
        elif ce_pos and not pe_pos:
            err_msg = (
                f"🚨 *[CRITICAL ALERT] PE position missing after CE filled!*\n"
                f"Rolling back naked CE leg ({ce_info['symbol']}) immediately..."
            )
            print(err_msg)
            self.notifier.send_message(err_msg)
            self._rollback_leg(ce_info, size, "CE")
            return report
        elif pe_pos and not ce_pos:
            err_msg = (
                f"🚨 *[CRITICAL ALERT] CE position missing after PE filled!*\n"
                f"Rolling back naked PE leg ({pe_info['symbol']}) immediately..."
            )
            print(err_msg)
            self.notifier.send_message(err_msg)
            self._rollback_leg(pe_info, size, "PE")
            return report

        ce_entry = float(ce_pos.get("entry_price") or 0.0)
        pe_entry = float(pe_pos.get("entry_price") or 0.0)

        report["ce"]["entry_price"] = ce_entry
        report["pe"]["entry_price"] = pe_entry

        print(f"[*] CE Confirmed: {ce_info['symbol']} | Real Entry: {ce_entry} USD")
        print(f"[*] PE Confirmed: {pe_info['symbol']} | Real Entry: {pe_entry} USD")

        # ------------------------------------------------------------------
        # STEP 3: ATTACH 100% COMBO A BRACKET STOP-LOSS (WITH 3-ATTEMPT RETRY)
        # ------------------------------------------------------------------
        print("\n>>> STEP 3: ATTACHING 100% COMBO A BRACKET STOP LOSS ORDERS <<<")
        ce_tick = float(ce_info.get("tick_size") or 0.1)
        pe_tick = float(pe_info.get("tick_size") or 0.1)

        raw_ce_sl = ce_entry * self.sl_multiplier
        raw_pe_sl = pe_entry * self.sl_multiplier

        ce_sl_trigger = self._round_to_tick_size(raw_ce_sl, ce_tick)
        pe_sl_trigger = self._round_to_tick_size(raw_pe_sl, pe_tick)

        report["ce"]["sl_trigger"] = ce_sl_trigger
        report["pe"]["sl_trigger"] = pe_sl_trigger
        report["ce"]["tick_size"] = ce_tick
        report["pe"]["tick_size"] = pe_tick
        report["ce"]["sl_mode"] = "100_PERCENT"
        report["pe"]["sl_mode"] = "100_PERCENT"
        report["strategy"] = "COMBO_A"
        report["trail_status"] = "ARMED"

        print(f"[CE SL Setup] Trigger @ {ce_sl_trigger} USD (Pure Market Stop, Tick: {ce_tick})")
        ce_sl_oid = self._place_bracket_sl_with_retry(
            ce_info["id"], ce_sl_trigger, "CE", tick_size=ce_tick, max_retries=3
        )

        print(f"[PE SL Setup] Trigger @ {pe_sl_trigger} USD (Pure Market Stop, Tick: {pe_tick})")
        pe_sl_oid = self._place_bracket_sl_with_retry(
            pe_info["id"], pe_sl_trigger, "PE", tick_size=pe_tick, max_retries=3
        )

        report["ce"]["sl_order_id"] = ce_sl_oid
        report["pe"]["sl_order_id"] = pe_sl_oid

        # Fail-Safe: If Bracket SL failed after 3 retries, do NOT leave naked exposure!
        if not ce_sl_oid or not pe_sl_oid:
            emergency_msg = (
                "🚨 *[CRITICAL EMERGENCY] Bracket Stop-Loss attachment failed after 3 retries!*\n"
                "⚡ Executing protective emergency square-off to avoid naked positions..."
            )
            print(f"\n{emergency_msg}\n")
            self.notifier.send_message(emergency_msg)
            self._emergency_close_strangle(ce_info, pe_info, size)
            report["success"] = False
            return report

        # ------------------------------------------------------------------
        # 10 SECOND REST (Stop Order Confirmation Wait)
        # ------------------------------------------------------------------
        print("\n[WAIT] 10 second ruk rahe hain taaki exchange par Bracket SL verify ho sakein...")
        for sec in range(10, 0, -1):
            print(f" -> Bracket verification in {sec}s...", end="\r")
            time.sleep(1)
        print("\n[SYNC] 10 second poore hue! Ab open bracket orders verify kiye ja rahe hain.\n")

        # ------------------------------------------------------------------
        # STEP 4: VERIFY ACTIVE BRACKET ORDERS IN ORDERBOOK
        # ------------------------------------------------------------------
        print(">>> STEP 4: VERIFYING BRACKET SL REGISTRATION <<<")
        open_orders = self._get_open_orders()

        ce_sl_active = self._verify_bracket_in_orders(open_orders, ce_info["id"], ce_sl_trigger, tick_size=ce_tick)
        pe_sl_active = self._verify_bracket_in_orders(open_orders, pe_info["id"], pe_sl_trigger, tick_size=pe_tick)

        report["ce"]["sl_verified"] = ce_sl_active
        report["pe"]["sl_verified"] = pe_sl_active
        report["success"] = bool(ce_sl_active and pe_sl_active)

        # ------------------------------------------------------------------
        # STEP 5: FINAL CONFIRMATION (DELIVER TO TELEGRAM)
        # ------------------------------------------------------------------
        print("\n==================================================")
        if report["success"]:
            print(">>> STATUS: ALL ORDERS & BRACKET-SL 100% VERIFIED <<<")
            self._send_final_notification(report)
        else:
            warn_msg = (
                f"⚠️ *DELTA BOT WARNING*\nPositions open hain par Bracket SL verify nahi hua!\n"
                f"CE Active: {ce_sl_active} | PE Active: {pe_sl_active}"
            )
            print(warn_msg)
            self.notifier.send_message(warn_msg)
        print("==================================================")

        return report

    def _fetch_l2_snapshot(self, product_id: int) -> tuple[float, float, float, float]:
        """Fetch (best_bid, best_ask, bid_size, ask_size) from public /v2/l2orderbook/{id}."""
        resp = self.client.request("GET", f"/v2/l2orderbook/{int(product_id)}")
        res = (resp or {}).get("result") or {}
        buys = res.get("buy") or []
        sells = res.get("sell") or []
        bid = float(buys[0].get("price") or buys[0].get("limit_price") or 0.0) if buys else 0.0
        bid_sz = float(buys[0].get("size") or 0.0) if buys else 0.0
        ask = float(sells[0].get("price") or sells[0].get("limit_price") or 0.0) if sells else 0.0
        ask_sz = float(sells[0].get("size") or 0.0) if sells else 0.0
        return bid, ask, bid_sz, ask_sz

    def wait_for_liquid_spread(
        self,
        product_id: int,
        max_spread: float = 50.0,
        timeout_sec: float = 300.0,
        poll_sec: float = 5.0,
        sleep_fn: Any = time.sleep,
    ) -> tuple[bool, float, float, float]:
        """Poll L2 orderbook every 5s up to 300s until spread <= $50/BTC and L1 depth > 0."""
        elapsed = 0.0
        while True:
            bid, ask, bid_sz, ask_sz = self._fetch_l2_snapshot(product_id)
            spread = ask - bid
            if bid > 0.0 and ask >= bid and bid_sz > 0.0 and ask_sz > 0.0 and spread <= max_spread:
                return True, bid, ask, min(bid_sz, ask_sz)
            if elapsed >= timeout_sec:
                return False, bid, ask, 0.0
            step = min(poll_sec, timeout_sec - elapsed)
            sleep_fn(step)
            elapsed += step

    @staticmethod
    def compute_dynamic_slices(total_lots: int, min_l1_lots: float) -> list[int]:
        """Compute dynamic L1 slices: safe_slice = min(rem, int(0.75 * min_l1_lots), 500)."""
        if total_lots <= 0:
            return []
        cap = max(1, min(int(0.75 * min_l1_lots), 500)) if min_l1_lots >= 2.0 else min(total_lots, 500)
        slices: list[int] = []
        rem = int(total_lots)
        while rem > 0:
            s = min(rem, cap)
            slices.append(s)
            rem -= s
        return slices

    def _execute_two_stage_slice(
        self,
        product_id: int,
        symbol: str,
        side: str,
        size: int,
        tick_size: float,
        post_only_wait_sec: float = 10.0,
        sleep_fn: Any = time.sleep,
    ) -> tuple[int, float, list[dict[str, Any]]]:
        """Stage 1: post_only limit + edit_order re-peg; Stage 2: IOC + instant market_order top-up."""
        fills: list[tuple[int, float]] = []
        orders_meta: list[dict[str, Any]] = []
        bid, ask, _, _ = self._fetch_l2_snapshot(product_id)
        if self.dry_run:
            px = bid if side == "sell" else ask
            return size, px, [{"stage": "DRY_RUN", "symbol": symbol, "side": side, "filled": size, "avg_px": px}]

        rem = int(size)
        peg_px = self._round_to_tick_size((ask - tick_size) if side == "sell" else (bid + tick_size), tick_size)
        if side == "sell" and peg_px <= bid:
            peg_px = self._round_to_tick_size(bid + tick_size, tick_size)
        if side == "buy" and peg_px >= ask:
            peg_px = self._round_to_tick_size(max(tick_size, ask - tick_size), tick_size)

        po_payload = {
            "product_id": int(product_id),
            "size": rem,
            "side": side,
            "order_type": "limit_order",
            "limit_price": self._format_price(peg_px, tick_size),
            "post_only": True,
        }
        po_resp = self.client.request("POST", "/v2/orders", payload=po_payload)
        po_res = (po_resp or {}).get("result") or {}
        po_id = po_res.get("id")
        if po_id and po_res.get("state") in {"open", "pending"}:
            sleep_fn(post_only_wait_sec / 2.0)
            b2, a2, _, _ = self._fetch_l2_snapshot(product_id)
            repeg = self._round_to_tick_size((a2 - tick_size) if side == "sell" else (b2 + tick_size), tick_size)
            self.client.request(
                "PUT", "/v2/orders",
                payload={"id": int(po_id), "product_id": int(product_id), "limit_price": self._format_price(repeg, tick_size)},
            )
            sleep_fn(post_only_wait_sec / 2.0)
            chk = (self.client.request("GET", f"/v2/orders/{po_id}") or {}).get("result") or {}
            if chk.get("state") in {"open", "pending"}:
                self.client.request("DELETE", "/v2/orders", payload={"id": int(po_id), "product_id": int(product_id)})
                chk = (self.client.request("GET", f"/v2/orders/{po_id}") or {}).get("result") or chk
            po_unfilled = int(chk.get("unfilled_size") if chk.get("unfilled_size") is not None else rem)
            po_filled = max(0, rem - po_unfilled)
            if po_filled > 0 and chk.get("average_fill_price") is not None:
                fills.append((po_filled, float(chk["average_fill_price"])))
                orders_meta.append({"stage": "POST_ONLY", "order_id": po_id, "filled": po_filled, "avg_px": float(chk["average_fill_price"])})
            rem -= po_filled
        elif po_res.get("state") in {"closed", "filled"}:
            po_unfilled = int(po_res.get("unfilled_size") or 0)
            po_filled = max(0, rem - po_unfilled)
            if po_filled > 0 and po_res.get("average_fill_price") is not None:
                fills.append((po_filled, float(po_res["average_fill_price"])))
                orders_meta.append({"stage": "POST_ONLY", "order_id": po_id, "filled": po_filled, "avg_px": float(po_res["average_fill_price"])})
            rem -= po_filled

        if rem > 0:
            b3, a3, _, _ = self._fetch_l2_snapshot(product_id)
            ioc_px = self._format_price(self._round_to_tick_size(b3 if side == "sell" else a3, tick_size), tick_size)
            ioc_resp = self.client.request(
                "POST", "/v2/orders",
                payload={"product_id": int(product_id), "size": rem, "side": side, "order_type": "limit_order", "time_in_force": "ioc", "limit_price": ioc_px},
            )
            ioc_res = (ioc_resp or {}).get("result") or {}
            ioc_unfilled = int(ioc_res.get("unfilled_size") if ioc_res.get("unfilled_size") is not None else (rem if ioc_res.get("state") == "cancelled" else 0))
            ioc_filled = max(0, rem - ioc_unfilled)
            if ioc_filled > 0 and ioc_res.get("average_fill_price") is not None:
                fills.append((ioc_filled, float(ioc_res["average_fill_price"])))
                orders_meta.append({"stage": "IOC", "order_id": ioc_res.get("id"), "filled": ioc_filled, "avg_px": float(ioc_res["average_fill_price"])})
            rem -= ioc_filled

        if rem > 0:
            mkt_resp = self.client.request(
                "POST", "/v2/orders",
                payload={"product_id": int(product_id), "size": rem, "side": side, "order_type": "market_order"},
            )
            mkt_res = (mkt_resp or {}).get("result") or {}
            mkt_unfilled = int(mkt_res.get("unfilled_size") or 0)
            mkt_filled = max(0, rem - mkt_unfilled)
            if mkt_filled > 0 and mkt_res.get("average_fill_price") is not None:
                fills.append((mkt_filled, float(mkt_res["average_fill_price"])))
                orders_meta.append({"stage": "MKT_TOPUP", "order_id": mkt_res.get("id"), "filled": mkt_filled, "avg_px": float(mkt_res["average_fill_price"])})

        tot_f = sum(q for q, _ in fills)
        vwap = (sum(q * p for q, p in fills) / tot_f) if tot_f > 0 else 0.0
        return tot_f, vwap, orders_meta

    def get_open_btc_option_positions(self) -> list[dict[str, Any]]:
        """Query GET /v2/positions/margined and return non-zero C-BTC-* / P-BTC-* positions."""
        req_fn = getattr(self.client, "request_private", None) or getattr(self.client, "request", None)
        if not req_fn:
            return []
        resp = req_fn("GET", "/v2/positions/margined")
        if not isinstance(resp, dict) or not resp.get("success"):
            return []
        rows = resp.get("result")
        if not isinstance(rows, list):
            return []
        active: list[dict[str, Any]] = []
        for pos in rows:
            sym = str(pos.get("product_symbol") or "")
            sz = int(float(pos.get("size") or 0))
            if sym.startswith(("C-BTC-", "P-BTC-")) and sz != 0:
                active.append({"product_symbol": sym, "size": sz})
        return active

    def execute_smart_strangle(
        self,
        ce_info: dict[str, Any],
        pe_info: dict[str, Any],
        size: int = 1,
        tp_pct: float = 0.50,
        cooldown_sec: float = 10.0,
        sleep_fn: Any = time.sleep,
    ) -> dict[str, Any]:
        """Smart Reference Execution: Active-position guard, clock check, 300s spread guard, dynamic L1 slicing, and mark_price brackets."""
        report: dict[str, Any] = {
            "ce": {"product_id": ce_info["id"], "symbol": ce_info["symbol"]},
            "pe": {"product_id": pe_info["id"], "symbol": pe_info["symbol"]},
            "size": size,
            "success": False,
            "slices": [],
            "brackets": {},
        }
        active_pos = self.get_open_btc_option_positions()
        if active_pos:
            summary = ", ".join(f"{p['product_symbol']}:{p['size']}" for p in active_pos)
            report["status"] = "SKIPPED_ACTIVE_POSITION"
            report["active_positions"] = active_pos
            report["skip_reason"] = f"Active position already open ({summary})"
            return report

        if not self.dry_run and hasattr(self.client, "check_clock_drift"):
            self.client.check_clock_drift(5.0)

        ok_ce, b_ce, a_ce, l1_ce = self.wait_for_liquid_spread(int(ce_info["id"]), sleep_fn=sleep_fn)
        ok_pe, b_pe, a_pe, l1_pe = self.wait_for_liquid_spread(int(pe_info["id"]), sleep_fn=sleep_fn)
        if not ok_ce or not ok_pe:
            report["skip_reason"] = f"Illiquid spread > 300s (ce_ok={ok_ce}, pe_ok={ok_pe})"
            return report
        report["ce"]["ref_mid"] = round(0.5 * (b_ce + a_ce), 4)
        report["pe"]["ref_mid"] = round(0.5 * (b_pe + a_pe), 4)

        min_l1 = min(l1_ce, l1_pe)
        slices = self.compute_dynamic_slices(size, min_l1)
        report["slices"] = slices

        ce_tick = float(ce_info.get("tick_size") or 0.1)
        pe_tick = float(pe_info.get("tick_size") or 0.1)
        ce_fills: list[tuple[int, float]] = []
        pe_fills: list[tuple[int, float]] = []
        ce_orders: list[dict[str, Any]] = []
        pe_orders: list[dict[str, Any]] = []

        for idx, sl_sz in enumerate(slices):
            f_ce, v_ce, m_ce = self._execute_two_stage_slice(int(ce_info["id"]), ce_info["symbol"], "sell", sl_sz, ce_tick, sleep_fn=sleep_fn)
            f_pe, v_pe, m_pe = self._execute_two_stage_slice(int(pe_info["id"]), pe_info["symbol"], "sell", sl_sz, pe_tick, sleep_fn=sleep_fn)
            ce_orders.extend(m_ce)
            pe_orders.extend(m_pe)
            if f_ce > 0:
                ce_fills.append((f_ce, v_ce))
            if f_pe > 0:
                pe_fills.append((f_pe, v_pe))
            if idx < len(slices) - 1 and cooldown_sec > 0:
                sleep_fn(0.05 if self.dry_run else cooldown_sec)

        tot_ce = sum(q for q, _ in ce_fills)
        tot_pe = sum(q for q, _ in pe_fills)
        if tot_ce <= 0 or tot_ce != tot_pe:
            report["error"] = f"Quantity parity mismatch: CE={tot_ce}, PE={tot_pe}"
            return report

        ce_vwap = sum(q * p for q, p in ce_fills) / tot_ce
        pe_vwap = sum(q * p for q, p in pe_fills) / tot_pe
        report["ce"]["entry_price"] = round(ce_vwap, 4)
        report["pe"]["entry_price"] = round(pe_vwap, 4)
        report["ce"]["filled_qty"] = tot_ce
        report["pe"]["filled_qty"] = tot_pe
        report["ce"]["orders"] = ce_orders
        report["pe"]["orders"] = pe_orders

        for leg_key, info, vwap, tick in [("ce", ce_info, ce_vwap, ce_tick), ("pe", pe_info, pe_vwap, pe_tick)]:
            tp_trig = self._round_to_tick_size(max(tick, vwap * (1.0 - tp_pct)), tick)
            tp_lmt = self._round_to_tick_size(tp_trig + tick, tick)
            sl_trig = self._round_to_tick_size(vwap * self.sl_multiplier, tick)
            br_payload = {
                "product_id": int(info["id"]),
                "product_symbol": info["symbol"],
                "stop_loss_order": {"order_type": "market_order", "stop_price": self._format_price(sl_trig, tick)},
                "take_profit_order": {
                    "order_type": "limit_order",
                    "stop_price": self._format_price(tp_trig, tick),
                    "limit_price": self._format_price(tp_lmt, tick),
                },
                "bracket_stop_trigger_method": "mark_price",
            }
            br_ok = True
            if not self.dry_run:
                br_resp = self.client.request("POST", "/v2/orders/bracket", payload=br_payload)
                br_ok = bool(br_resp and br_resp.get("success"))
            report["brackets"][leg_key] = {**br_payload, "bracket_ok": br_ok}

        report["success"] = True
        return report

    def _market_sell(self, product_id: int, size: int, leg_name: str, symbol: str) -> bool:
        """Places market sell order with immediate cancellation detection."""
        payload = {
            "product_id": product_id,
            "size": size,
            "side": "sell",
            "order_type": "market_order",
        }
        resp = self.client.request("POST", "/v2/orders", payload=payload)
        success = resp.get("success", False) if resp else False
        if success:
            res_data = resp.get("result", {})
            oid = res_data.get("id")
            state = res_data.get("state")
            cancellation_reason = res_data.get("cancellation_reason")

            # 1. Immediate cancellation check from order placement response
            if state == "cancelled":
                print(f"[{leg_name} CANCELLED BY EXCHANGE] {symbol} (Order ID: {oid}) | Reason: {cancellation_reason}")
                return False

            # 2. If not filled/closed, poll order status to verify fill vs matching cancellation
            if state not in ("closed", "filled"):
                time.sleep(1)
                order_check = self.client.request("GET", f"/v2/orders/{oid}")
                if order_check and order_check.get("success"):
                    checked_data = order_check.get("result", {})
                    checked_state = checked_data.get("state")
                    if checked_state == "cancelled":
                        reason = checked_data.get("cancellation_reason") or "orderbook_liquidity_exhausted"
                        print(f"[{leg_name} CANCELLED ON MATCHING] {symbol} (Order ID: {oid}) | Reason: {reason}")
                        return False

            print(f"[{leg_name} SOLD & FILLED] {symbol} (Product: {product_id}) | Order ID: {oid}")
            return True
        else:
            print(f"[{leg_name} FAILED] {resp}")
            return False

    def _rollback_leg(self, leg_info: dict[str, Any], size: int, leg_name: str) -> bool:
        """
        Immediately neutralizes unhedged leg via Market Buy with reduce_only=True.
        Falls back to aggressive Limit IOC/GTC if market order cancels on thin book.
        """
        prod_id = leg_info["id"]
        sym = leg_info["symbol"]
        rollback_payload = {
            "product_id": prod_id,
            "size": size,
            "side": "buy",
            "order_type": "market_order",
            "reduce_only": True,
        }
        rollback_res = self.client.request("POST", "/v2/orders", payload=rollback_payload)
        is_cancelled = False

        if rollback_res and rollback_res.get("success"):
            r_data = rollback_res.get("result", {})
            if r_data.get("state") == "cancelled":
                is_cancelled = True
                reason = r_data.get("cancellation_reason") or "order_size_not_available_in_orderbook"
                print(f"[ROLLBACK] Market buy cancelled by exchange: {reason}")
        else:
            is_cancelled = True

        if is_cancelled:
            print(f"[ROLLBACK FALLBACK] Market buy failed/cancelled. Attempting aggressive Limit fallback for {sym}...")
            leg_tick = float(leg_info.get("tick_size") or 0.1)
            best_ask = float(leg_info.get("best_ask") or 0.0)
            mark_p = float(leg_info.get("mark_price") or 0.0)
            aggressive_px = best_ask if best_ask > 0 else (mark_p * 1.25 if mark_p > 0 else 0.0)
            if aggressive_px > 0:
                rounded_px = self._round_to_tick_size(aggressive_px, leg_tick)
                px_str = self._format_price(rounded_px, leg_tick)
                limit_payload = {
                    "product_id": prod_id,
                    "size": size,
                    "side": "buy",
                    "order_type": "limit_order",
                    "limit_price": px_str,
                    "reduce_only": True,
                    "time_in_force": "ioc",
                }
                limit_res = self.client.request("POST", "/v2/orders", payload=limit_payload)
                if limit_res and limit_res.get("success") and limit_res.get("result", {}).get("state") != "cancelled":
                    is_cancelled = False
                else:
                    limit_payload["time_in_force"] = "gtc"
                    gtc_res = self.client.request("POST", "/v2/orders", payload=limit_payload)
                    if gtc_res and gtc_res.get("success") and gtc_res.get("result", {}).get("state") != "cancelled":
                        is_cancelled = False

        if not is_cancelled:
            rb_msg = (
                f"🛡️ *[ROLLBACK SUCCESSFUL] Naked {leg_name} position closed via Buy.*\n"
                f"Contract: `{sym}` | Size: {size}\n"
                "Account is FLAT. Strategy safely aborted (Zero unhedged risk)."
            )
            print(f"\n{rb_msg}\n")
            self.notifier.send_message(rb_msg)
            return True
        else:
            rb_msg = (
                f"💥 *[ROLLBACK FAILED] Could not close naked {leg_name} position!*\n"
                f"Contract: `{sym}` | Response: {rollback_res}\n"
                "🚨 IMMEDIATE MANUAL INTERVENTION REQUIRED ON DELTA EXCHANGE!"
            )
            print(f"\n{rb_msg}\n")
            self.notifier.send_message(rb_msg)
            return False

    def _emergency_close_strangle(
        self,
        ce_info: dict[str, Any],
        pe_info: dict[str, Any],
        size: int,
    ) -> None:
        """Emergency square-off of both strangle legs if bracket SL placement completely fails."""
        print("\n🚨 [EMERGENCY CLEANUP] Closing both CE and PE legs to prevent naked exposure...")
        self._rollback_leg(ce_info, size, "CE")
        self._rollback_leg(pe_info, size, "PE")

    def _get_open_positions(self) -> list[dict[str, Any]]:
        resp = self.client.request("GET", "/v2/positions?underlying_asset_symbol=BTC")
        if not resp or not resp.get("success"):
            return []
        res = resp.get("result", [])
        return res if isinstance(res, list) else [res]

    def _find_position(self, positions: list[dict[str, Any]], product_id: int) -> dict[str, Any] | None:
        """Matches active position with size != 0 (ignoring closed 0-size records)."""
        for p in positions:
            if int(p.get("product_id", 0)) == int(product_id) and int(p.get("size", 0)) != 0:
                return p
        return None

    @staticmethod
    def _round_to_tick_size(price: float, tick_size: float) -> float:
        """
        Rounds price to the nearest valid multiple of tick_size using Decimal.
        Ensures strict compliance with Delta Exchange orderbook price filters.
        """
        if not tick_size or tick_size <= 0:
            return round(price, 2)
        d_price = Decimal(str(round(price, 8)))
        d_tick = Decimal(str(tick_size))
        num_ticks = (d_price / d_tick).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        rounded = num_ticks * d_tick
        return float(rounded)

    @staticmethod
    def _format_price(price: float, tick_size: float = 0.1) -> str:
        """Formats price as clean string matching tick_size precision without scientific notation."""
        if not tick_size or tick_size <= 0:
            return str(round(price, 2))
        if tick_size >= 1.0 and float(price).is_integer():
            return str(int(price))
        dec_places = abs(Decimal(str(tick_size)).as_tuple().exponent)
        return f"{price:.{dec_places}f}"

    def _place_bracket_sl(
        self,
        product_id: int,
        trigger_price: float,
        leg_name: str,
        tick_size: float = 0.1,
    ) -> int | None:
        price_str = self._format_price(trigger_price, tick_size)
        payload = {
            "product_id": product_id,
            "stop_loss_order": {
                "order_type": "market_order",
                "stop_price": price_str,
            },
            "bracket_stop_trigger_method": "last_traded_price",
        }
        resp = self.client.request("POST", "/v2/orders/bracket", payload=payload)
        if resp and resp.get("success"):
            sl_info = resp.get("result", {}).get("stop_loss_order", {})
            oid = sl_info.get("id")
            print(
                f"[{leg_name} BRACKET SL ATTACHED] ID: {oid} | Trigger: {price_str} USD (Market Order, Tick: {tick_size})"
            )
            return oid
        else:
            print(f"[{leg_name} BRACKET SL FAILED] Response: {resp}")
            return None

    def _place_bracket_sl_with_retry(
        self,
        product_id: int,
        trigger_price: float,
        leg_name: str,
        tick_size: float = 0.1,
        max_retries: int = 3,
        retry_delay: float = 2.0,
    ) -> int | None:
        """Attempts to attach pure stop-market bracket order with up to max_retries."""
        for attempt in range(1, max_retries + 1):
            oid = self._place_bracket_sl(product_id, trigger_price, leg_name, tick_size=tick_size)
            if oid:
                return oid
            if attempt < max_retries:
                print(
                    f"[RETRY {attempt}/{max_retries}] Bracket SL for {leg_name} failed. Retrying in {retry_delay}s..."
                )
                time.sleep(retry_delay)
        return None

    def _get_open_orders(self) -> list[dict[str, Any]]:
        resp = self.client.request("GET", "/v2/orders?state=open")
        if not resp or not resp.get("success"):
            return []
        res = resp.get("result", [])
        if isinstance(res, list):
            return [o for o in res if isinstance(o, dict)]
        if isinstance(res, dict):
            return [res]
        return []

    def _verify_bracket_in_orders(
        self,
        orders: list[dict[str, Any]],
        product_id: int,
        expected_trigger: float,
        tick_size: float = 0.1,
    ) -> bool:
        tolerance = max(0.2, tick_size)
        for o in orders:
            p_id = int(o.get("product_id", 0))
            is_bracket = o.get("bracket_order", False) or (o.get("stop_order_type") == "stop_loss_order")
            stop_price = float(o.get("stop_price") or 0.0)

            if p_id == int(product_id) and is_bracket and abs(stop_price - expected_trigger) <= tolerance:
                return True
        return False

    def _send_final_notification(self, report: dict[str, Any]):
        size = report.get("size", 1)
        target_lots = int(report.get("target_lots", TARGET_LOTS))
        sizing_msg = report.get("sizing_msg", "")
        ce = report.get("ce", {})
        pe = report.get("pe", {})
        ce_info = report.get("ce_info", {})
        pe_info = report.get("pe_info", {})

        ce_entry = float(ce.get("entry_price") or 0.0)
        pe_entry = float(pe.get("entry_price") or 0.0)
        ce_sl = float(ce.get("sl_trigger") or (ce_entry * 2.0))
        pe_sl = float(pe.get("sl_trigger") or (pe_entry * 2.0))

        ce_bid_depth = float(ce_info.get("bid_size") or ce.get("bid_size") or 0.0)
        pe_bid_depth = float(pe_info.get("bid_size") or pe.get("bid_size") or 0.0)

        ce_ask = float(ce_info.get("best_ask") or 0.0)
        ce_bid = float(ce_info.get("best_bid") or 0.0)
        ce_mark = float(ce_info.get("mark_price") or ce_entry or 1.0)
        ce_spread_pct = ((ce_ask - ce_bid) / ce_mark * 100.0) if ce_mark > 0 and ce_ask > 0 else 1.20

        pe_ask = float(pe_info.get("best_ask") or 0.0)
        pe_bid = float(pe_info.get("best_bid") or 0.0)
        pe_mark = float(pe_info.get("mark_price") or pe_entry or 1.0)
        pe_spread_pct = ((pe_ask - pe_bid) / pe_mark * 100.0) if pe_mark > 0 and pe_ask > 0 else 1.40

        total_credit = (ce_entry + pe_entry) * size * 0.001

        spot_price = float(report.get("spot_price") or ce_info.get("spot_price") or 0.0)
        if spot_price <= 0:
            ce_strike = float(ce_info.get("strike_price") or 0.0)
            pe_strike = float(pe_info.get("strike_price") or 0.0)
            if ce_strike > 0 and pe_strike > 0:
                spot_price = (ce_strike + pe_strike) / 2.0
            else:
                spot_price = 95000.0

        fill_delay_sec = report.get("fill_delay_sec")
        msg = TelegramNotifier.format_entry_alert(
            date_str=datetime.now().strftime("%Y-%m-%d"),
            time_str=datetime.now().strftime("%H:%M:%S IST"),
            spot_price=spot_price,
            target_lots=target_lots,
            allocated_lots=size,
            sizing_msg=sizing_msg,
            ce_symbol=ce.get("symbol", "BTC-CE"),
            ce_entry_price=ce_entry,
            ce_sl=ce_sl,
            ce_bid_depth=ce_bid_depth,
            ce_spread_pct=ce_spread_pct,
            pe_symbol=pe.get("symbol", "BTC-PE"),
            pe_entry_price=pe_entry,
            pe_sl=pe_sl,
            pe_bid_depth=pe_bid_depth,
            pe_spread_pct=pe_spread_pct,
            total_credit=total_credit,
            fill_delay_sec=fill_delay_sec,
        )
        print("\n" + msg + "\n")
        self.notifier.send_message(msg, is_trade_alert=True)

    def trail_surviving_leg_to_cost(
        self,
        stopped_leg_name: str,
        surviving_leg_info: dict[str, Any],
        surviving_entry_price: float,
        old_sl_order_id: int | None = None,
        tick_size: float = 0.1,
        stopped_leg_info: dict[str, Any] | None = None,
        current_mark_price: float | None = None,
    ) -> dict[str, Any]:
        """
        Combo A Cost-to-Cost / 0.95x Profit-Lock Trail:
        The instant either leg triggers its SL, the surviving leg's SL is moved to entry * cost_trail_multiplier (0.95x).
        1. Verifies current_mark_price < new_sl_price * 0.98 before modifying brackets.
        2. Cancels old SL bracket/stop order if provided or open.
        3. Places new pure stop-loss bracket at cost_sl_trigger.
        4. Sends Telegram notification.
        """
        surviving_pid = int(surviving_leg_info.get("product_id") or surviving_leg_info.get("id", 0))
        surviving_sym = surviving_leg_info.get("symbol", f"ID_{surviving_pid}")
        surviving_tick = float(surviving_leg_info.get("tick_size") or tick_size)

        cost_sl_trigger = self._round_to_tick_size(surviving_entry_price * self.cost_trail_multiplier, surviving_tick)
        mark_px = current_mark_price
        if mark_px is None and surviving_pid:
            try:
                pos_list = self._get_open_positions()
                pos_row = self._find_position(pos_list, surviving_pid)
                if pos_row and pos_row.get("mark_price") is not None:
                    mark_px = float(pos_row["mark_price"])
            except Exception:
                mark_px = None

        if mark_px is not None and mark_px > 0 and mark_px >= (cost_sl_trigger * 0.98):
            print(
                f"[COMBO A TRAIL SKIP] {surviving_sym} mark={mark_px:.4f} >= 0.98 * new_SL ({cost_sl_trigger * 0.98:.4f}); keeping old bracket."
            )
            return {
                "success": False,
                "skipped_reason": "MARK_PRICE_ABOVE_SAFE_BUFFER",
                "stopped_leg": stopped_leg_name,
                "surviving_symbol": surviving_sym,
                "surviving_product_id": surviving_pid,
                "current_mark_price": mark_px,
                "cost_sl_trigger": cost_sl_trigger,
                "new_sl_order_id": None,
            }

        print(f"\n[COMBO A TRAIL] Moving surviving leg {surviving_sym} SL to profit-lock: {cost_sl_trigger} USD...")

        # 1. Cancel previous SL order
        if old_sl_order_id:
            try:
                self.client.request(
                    "DELETE", "/v2/orders", payload={"id": old_sl_order_id, "product_id": surviving_pid}
                )
            except Exception as e:
                print(f"[WARN] Error cancelling old SL order {old_sl_order_id}: {e}")
        else:
            open_orders = self._get_open_orders()
            for o in open_orders:
                if int(o.get("product_id", 0)) == surviving_pid and (
                    o.get("bracket_order") or o.get("stop_order_type") == "stop_loss_order" or o.get("stop_price")
                ):
                    o_id = o.get("id")
                    if o_id:
                        self.client.request("DELETE", "/v2/orders", payload={"id": o_id, "product_id": surviving_pid})

        # 2. Place new bracket SL at cost
        new_sl_oid = self._place_bracket_sl_with_retry(
            product_id=surviving_pid,
            trigger_price=cost_sl_trigger,
            leg_name=f"{surviving_sym} (COST_TRAIL)",
            tick_size=surviving_tick,
            max_retries=3,
        )

        success = new_sl_oid is not None
        trail_result = {
            "success": success,
            "stopped_leg": stopped_leg_name,
            "surviving_symbol": surviving_sym,
            "surviving_product_id": surviving_pid,
            "cost_sl_trigger": cost_sl_trigger,
            "new_sl_order_id": new_sl_oid,
        }

        # 3. Telegram notification
        surviving_orig_sl = surviving_entry_price * self.sl_multiplier
        stopped_sym = (
            stopped_leg_info.get("symbol", f"{stopped_leg_name}_LEG")
            if stopped_leg_info
            else f"{stopped_leg_name}_LEG"
        )
        stopped_entry = (
            float(stopped_leg_info.get("entry_price") or surviving_entry_price)
            if stopped_leg_info
            else surviving_entry_price
        )
        stopped_exit = (
            float(stopped_leg_info.get("sl_trigger") or (stopped_entry * self.sl_multiplier))
            if stopped_leg_info
            else (stopped_entry * self.sl_multiplier)
        )

        msg = TelegramNotifier.format_cost_trail_alert(
            date_str=datetime.now().strftime("%Y-%m-%d"),
            time_str=datetime.now().strftime("%H:%M:%S IST"),
            stopped_leg=stopped_leg_name,
            stopped_symbol=stopped_sym,
            stopped_entry=stopped_entry,
            stopped_exit=stopped_exit,
            stopped_pnl_pct=-100.0,
            surviving_leg=surviving_sym,
            surviving_symbol=surviving_sym,
            surviving_entry=surviving_entry_price,
            surviving_orig_sl=surviving_orig_sl,
            new_sl_trigger=cost_sl_trigger,
            order_id=new_sl_oid,
        )
        print("\n" + msg + "\n")
        self.notifier.send_message(msg, is_trade_alert=True)

        return trail_result

    def monitor_and_update_cost_trail(self, state_file_path: str | None = None) -> dict[str, Any]:
        """
        Inspects active positions and state.json:
        If one leg was stopped out (position closed) and surviving leg is still open,
        triggers trail_surviving_leg_to_cost and updates state.json.
        """
        import json
        import os

        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        state_file = state_file_path or os.path.join(root_dir, "data", "state.json")

        if not os.path.exists(state_file):
            return {"status": "NO_STATE", "message": "No active state.json found"}

        with open(state_file, "r", encoding="utf-8") as f:
            state_data = json.load(f)

        if state_data.get("status") in ("CLOSED", "FAILED_EXIT"):
            return {"status": state_data.get("status"), "message": "Strategy already closed"}

        if state_data.get("trail_status") in ("TRAILED", "BOTH_CLOSED"):
            return {"status": "ALREADY_TRAILED", "message": f"Surviving leg state is {state_data.get('trail_status')}"}

        today_str = datetime.now().strftime("%Y-%m-%d")
        if state_data.get("trade_date") and state_data.get("trade_date") != today_str:
            return {
                "status": "STALE_DATE",
                "message": f"state.json date {state_data.get('trade_date')} does not match today {today_str}",
            }

        ce_data = state_data.get("ce", {})
        pe_data = state_data.get("pe", {})
        ce_pid = int(ce_data.get("product_id") or 0)
        pe_pid = int(pe_data.get("product_id") or 0)

        # Query live positions from exchange
        positions = self._get_open_positions()
        ce_pos = self._find_position(positions, ce_pid) if ce_pid else None
        pe_pos = self._find_position(positions, pe_pid) if pe_pid else None

        # Check if CE is stopped out while PE is still open
        if not ce_pos and pe_pos:
            res = self.trail_surviving_leg_to_cost(
                stopped_leg_name="CE",
                surviving_leg_info=pe_data,
                surviving_entry_price=float(pe_data.get("entry_price") or 0.0),
                old_sl_order_id=pe_data.get("sl_order_id"),
                tick_size=float(pe_data.get("tick_size") or 0.1),
                stopped_leg_info=ce_data,
            )
            state_data["trail_status"] = "TRAILED"
            state_data["stopped_leg"] = "CE"
            state_data["surviving_leg"] = "PE"
            state_data["pe"]["sl_trigger"] = res.get("cost_sl_trigger")
            state_data["pe"]["sl_mode"] = "COST_TO_COST"
            state_data["pe"]["sl_order_id"] = res.get("new_sl_order_id")
            with open(state_file, "w", encoding="utf-8") as f:
                json.dump(state_data, f, indent=2)
            return {"status": "TRAILED", "stopped_leg": "CE", "surviving_leg": "PE", "detail": res}

        # Check if PE is stopped out while CE is still open
        elif not pe_pos and ce_pos:
            res = self.trail_surviving_leg_to_cost(
                stopped_leg_name="PE",
                surviving_leg_info=ce_data,
                surviving_entry_price=float(ce_data.get("entry_price") or 0.0),
                old_sl_order_id=ce_data.get("sl_order_id"),
                tick_size=float(ce_data.get("tick_size") or 0.1),
                stopped_leg_info=pe_data,
            )
            state_data["trail_status"] = "TRAILED"
            state_data["stopped_leg"] = "PE"
            state_data["surviving_leg"] = "CE"
            state_data["ce"]["sl_trigger"] = res.get("cost_sl_trigger")
            state_data["ce"]["sl_mode"] = "COST_TO_COST"
            state_data["ce"]["sl_order_id"] = res.get("new_sl_order_id")
            with open(state_file, "w", encoding="utf-8") as f:
                json.dump(state_data, f, indent=2)
            return {"status": "TRAILED", "stopped_leg": "PE", "surviving_leg": "CE", "detail": res}

        # Both positions closed
        elif not ce_pos and not pe_pos:
            state_data["status"] = "CLOSED"
            state_data["trail_status"] = "BOTH_CLOSED"
            with open(state_file, "w", encoding="utf-8") as f:
                json.dump(state_data, f, indent=2)
            return {"status": "CLOSED", "message": "Both positions closed"}

        # Both positions still open -> Check if either breached 100% SL mark threshold
        else:
            ce_entry = float(ce_data.get("entry_price") or 0.0)
            pe_entry = float(pe_data.get("entry_price") or 0.0)
            ce_sl = float(ce_data.get("sl_trigger") or (ce_entry * self.sl_multiplier))
            pe_sl = float(pe_data.get("sl_trigger") or (pe_entry * self.sl_multiplier))

            ce_cur = float(ce_pos.get("mark_price") or 0.0)
            pe_cur = float(pe_pos.get("mark_price") or 0.0)

            if ce_cur >= ce_sl and ce_entry > 0:
                print(f"[BREACH DETECTED] CE mark {ce_cur} >= SL {ce_sl}. Closing CE...")
                self._rollback_leg(ce_data, abs(int(ce_pos.get("size", 1))), "CE")
                res = self.trail_surviving_leg_to_cost(
                    "CE",
                    pe_data,
                    pe_entry,
                    pe_data.get("sl_order_id"),
                    float(pe_data.get("tick_size") or 0.1),
                    stopped_leg_info=ce_data,
                )
                state_data["trail_status"] = "TRAILED"
                state_data["stopped_leg"] = "CE"
                state_data["surviving_leg"] = "PE"
                state_data["pe"]["sl_trigger"] = res.get("cost_sl_trigger")
                state_data["pe"]["sl_mode"] = "COST_TO_COST"
                with open(state_file, "w", encoding="utf-8") as f:
                    json.dump(state_data, f, indent=2)
                return {"status": "TRAILED", "stopped_leg": "CE", "surviving_leg": "PE"}

            if pe_cur >= pe_sl and pe_entry > 0:
                print(f"[BREACH DETECTED] PE mark {pe_cur} >= SL {pe_sl}. Closing PE...")
                self._rollback_leg(pe_data, abs(int(pe_pos.get("size", 1))), "PE")
                res = self.trail_surviving_leg_to_cost(
                    "PE",
                    ce_data,
                    ce_entry,
                    ce_data.get("sl_order_id"),
                    float(ce_data.get("tick_size") or 0.1),
                    stopped_leg_info=pe_data,
                )
                state_data["trail_status"] = "TRAILED"
                state_data["stopped_leg"] = "PE"
                state_data["surviving_leg"] = "CE"
                state_data["ce"]["sl_trigger"] = res.get("cost_sl_trigger")
                state_data["ce"]["sl_mode"] = "COST_TO_COST"
                with open(state_file, "w", encoding="utf-8") as f:
                    json.dump(state_data, f, indent=2)
                return {"status": "TRAILED", "stopped_leg": "PE", "surviving_leg": "CE"}

            return {"status": "OPEN_BOTH", "message": "Both legs healthy and within 100% SL threshold"}

    def square_off_with_retry(
        self,
        target_product_ids: list[int] | None = None,
        max_retries: int = 3,
        retry_delay: int = 4,
    ) -> dict[str, Any]:
        """
        Cancels open bracket orders and closes positions with up to `max_retries` attempts.
        Strict Blast-Radius Isolation:
        If `target_product_ids` is provided, only closes those specific strategy contracts,
        preserving all other BTC futures or discretionary positions on the account.
        """
        summary: dict[str, Any] = {
            "success": False,
            "attempts": 0,
            "closed_positions": [],
            "remaining_positions": [],
        }

        for attempt in range(1, max_retries + 1):
            summary["attempts"] = attempt
            print(f"\n[SQUARE-OFF ATTEMPT {attempt}/{max_retries}] Starting cleanup loop...")

            # 1. Cancel open orders
            print("[1/2] Cancelling pending orders...")
            if target_product_ids:
                open_orders = self._get_open_orders()
                for o in open_orders:
                    o_id = o.get("id")
                    p_id = int(o.get("product_id", 0))
                    if o_id and p_id in target_product_ids:
                        self.client.request("DELETE", "/v2/orders", payload={"id": o_id, "product_id": p_id})
            else:
                self.client.request("DELETE", "/v2/orders/all")
            time.sleep(1)

            # 2. Query open positions
            pos_resp = self.client.request("GET", "/v2/positions?underlying_asset_symbol=BTC")
            raw_positions = pos_resp.get("result", []) if pos_resp else []
            if isinstance(raw_positions, dict):
                raw_positions = [raw_positions]

            # Filter active positions matching target_product_ids
            active_positions = [
                p
                for p in raw_positions
                if int(p.get("size", 0)) != 0
                and (target_product_ids is None or int(p.get("product_id", 0)) in target_product_ids)
            ]

            if not active_positions:
                print(f"[SUCCESS] No open strategy positions detected on attempt {attempt}. Account is FLAT.")
                summary["success"] = True
                summary["remaining_positions"] = []
                return summary

            # 3. Close active positions via Market Order with Reduce-Only & Limit Fallback
            print(f"[2/2] Closing {len(active_positions)} active position(s)...")
            for pos in active_positions:
                size = int(pos.get("size", 0))
                prod_id = int(pos.get("product_id", 0))
                symbol = pos.get("product_symbol", f"ID_{prod_id}")
                side = "buy" if size < 0 else "sell"
                close_size = abs(size)

                # Primary Close: Market Order with reduce_only=True
                close_payload = {
                    "product_id": prod_id,
                    "size": close_size,
                    "side": side,
                    "order_type": "market_order",
                    "reduce_only": True,
                }
                close_resp = self.client.request("POST", "/v2/orders", payload=close_payload)
                success = False

                if close_resp and close_resp.get("success"):
                    res_state = close_resp.get("result", {}).get("state")
                    if res_state == "cancelled":
                        reason = (
                            close_resp.get("result", {}).get("cancellation_reason")
                            or "order_size_not_available_in_orderbook"
                        )
                        print(f"[*] Market {side} for {symbol} cancelled by exchange: {reason}")
                    else:
                        success = True

                # Automatic Fallback: If market order failed or cancelled, try aggressive limit order
                if not success:
                    print(f"[*] Attempting aggressive Limit fallback for {symbol}...")
                    t_info = {}
                    if symbol and not symbol.startswith("ID_"):
                        ticker_resp = self.client.request_public("GET", f"/v2/tickers/{symbol}")
                        if ticker_resp and ticker_resp.get("success"):
                            t_info = ticker_resp.get("result", {})

                    t_quotes = t_info.get("quotes") or {}
                    best_ask = float(t_quotes.get("best_ask") or 0.0)
                    best_bid = float(t_quotes.get("best_bid") or 0.0)
                    mark_p = float(t_info.get("mark_price") or 0.0)
                    tick_sz = float(t_info.get("tick_size") or 0.1)

                    if side == "buy":
                        aggressive_px = best_ask if best_ask > 0 else (mark_p * 1.25 if mark_p > 0 else 0.0)
                    else:
                        aggressive_px = best_bid if best_bid > 0 else (mark_p * 0.75 if mark_p > 0 else 0.0)

                    if aggressive_px > 0:
                        rounded_px = self._round_to_tick_size(aggressive_px, tick_sz)
                        px_str = self._format_price(rounded_px, tick_sz)
                        limit_payload = {
                            "product_id": prod_id,
                            "size": close_size,
                            "side": side,
                            "order_type": "limit_order",
                            "limit_price": px_str,
                            "reduce_only": True,
                            "time_in_force": "ioc",
                        }
                        limit_resp = self.client.request("POST", "/v2/orders", payload=limit_payload)
                        if (
                            limit_resp
                            and limit_resp.get("success")
                            and limit_resp.get("result", {}).get("state") != "cancelled"
                        ):
                            success = True
                            print(f"[*] Aggressive Limit IOC {side} for {symbol} @ {px_str} filled ✅")
                        else:
                            limit_payload["time_in_force"] = "gtc"
                            gtc_resp = self.client.request("POST", "/v2/orders", payload=limit_payload)
                            if (
                                gtc_resp
                                and gtc_resp.get("success")
                                and gtc_resp.get("result", {}).get("state") != "cancelled"
                            ):
                                success = True
                                print(f"[*] Aggressive Limit GTC {side} for {symbol} @ {px_str} placed ✅")

                summary["closed_positions"].append(
                    {
                        "symbol": symbol,
                        "size": close_size,
                        "side": side,
                        "success": success,
                        "attempt": attempt,
                    }
                )
                print(f"[*] Position {symbol} close order sent (Size: {close_size}, Side: {side}, Success: {success})")

            # Wait before re-checking
            print(f"[WAIT] Waiting {retry_delay}s for fills to settle before next verification...")
            time.sleep(retry_delay)

        # Final verification check
        final_resp = self.client.request("GET", "/v2/positions?underlying_asset_symbol=BTC")
        final_raw = final_resp.get("result", []) if final_resp else []
        if isinstance(final_raw, dict):
            final_raw = [final_raw]

        remaining = [
            p
            for p in final_raw
            if int(p.get("size", 0)) != 0
            and (target_product_ids is None or int(p.get("product_id", 0)) in target_product_ids)
        ]
        summary["remaining_positions"] = remaining
        summary["success"] = len(remaining) == 0

        return summary

    def square_off_all(self, target_product_ids: list[int] | None = None) -> dict[str, Any]:
        """Backwards-compatible wrapper calling square_off_with_retry."""
        return self.square_off_with_retry(target_product_ids=target_product_ids, max_retries=3, retry_delay=4)
