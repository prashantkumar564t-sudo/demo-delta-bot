#!/usr/bin/env python3
"""
ws_sl_tp_watcher.py
100% Python stdlib Delta Exchange Demo Private WebSocket SL/TP Notifier + 0.95x Profit-Lock Trail.
Connects over Direct Internet (0 proxy bytes for WS & Telegram) for dual sub-accounts:
- S1/S3 (teststrategy123): .env.sub123
- S2/S4 (teststrategy345): .env
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import hmac
import json
import logging
import os
import socket
import sqlite3
import ssl
import struct
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.api_client import DeltaApiClient
from services.notifier import TelegramNotifier
from services.order_manager import OrderManager

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
DEFAULT_WS_HOST = "socket-ind.testnet.deltaex.org"
DEFAULT_WS_PORT = 443


def parse_env_file(env_path: Path) -> dict[str, str]:
    kv: dict[str, str] = {}
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                kv[k.strip()] = v.strip().strip("'\"")
    return kv


def build_ws_auth_payload(api_key: str, api_secret: str, timestamp: str | None = None) -> dict[str, Any]:
    ts = timestamp or str(int(time.time()))
    sig = hmac.new(api_secret.encode("utf-8"), f"GET{ts}/live".encode(), hashlib.sha256).hexdigest()
    return {"type": "key-auth", "payload": {"api-key": api_key, "signature": sig, "timestamp": ts}}


def _resolve_db_path() -> Path:
    termux_db = Path.home() / "server/data/demo_delta_bot.db"
    if termux_db.parent.exists():
        return termux_db
    return ROOT_DIR / "data/ws_watcher.db"


class StdlibWebSocketClient:
    """Minimal RFC 6455 TLS WebSocket client using Python stdlib only (with optional HTTP CONNECT proxy)."""

    def __init__(
        self,
        host: str = DEFAULT_WS_HOST,
        port: int = DEFAULT_WS_PORT,
        path: str = "/",
        timeout: float = 20.0,
        proxy_host: str = "",
        proxy_port: int = 0,
        proxy_user: str = "",
        proxy_pass: str = "",
    ):
        self.host = host
        self.port = port
        self.path = path
        self.timeout = timeout
        self.proxy_host = proxy_host.strip()
        self.proxy_port = int(proxy_port or 0)
        self.proxy_user = proxy_user.strip()
        self.proxy_pass = proxy_pass.strip()
        self.sock: ssl.SSLSocket | None = None
        self.last_rx_ts: float = time.monotonic()

    def connect(self) -> None:
        if self.proxy_host and self.proxy_port > 0:
            raw = socket.create_connection((self.proxy_host, self.proxy_port), timeout=self.timeout)
            connect_req = f"CONNECT {self.host}:{self.port} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
            if self.proxy_user and self.proxy_pass:
                creds = base64.b64encode(f"{self.proxy_user}:{self.proxy_pass}".encode()).decode("ascii")
                connect_req += f"Proxy-Authorization: Basic {creds}\r\n"
            connect_req += "\r\n"
            raw.sendall(connect_req.encode("ascii"))
            t_buf = b""
            while b"\r\n\r\n" not in t_buf:
                chunk = raw.recv(4096)
                if not chunk:
                    raise ConnectionError("Proxy CONNECT tunnel closed prematurely")
                t_buf += chunk
            first_line = t_buf.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
            if "200" not in first_line:
                raise ConnectionError(f"Proxy CONNECT failed: {first_line}")
        else:
            raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        ctx = ssl.create_default_context()
        self.sock = ctx.wrap_socket(raw, server_hostname=self.host)
        self.sock.settimeout(self.timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed prematurely")
            buf += chunk
        status_line = buf.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        if "101" not in status_line:
            raise ConnectionError(f"WebSocket upgrade failed: {status_line}")
        self.last_rx_ts = time.monotonic()

    def _recv_exact(self, n: int) -> bytes:
        assert self.sock is not None
        out = bytearray()
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise ConnectionError("WebSocket socket closed")
            out.extend(chunk)
        return bytes(out)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self.sock is not None
        mask = os.urandom(4)
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_json(self, obj: dict[str, Any]) -> None:
        self._send_frame(0x1, json.dumps(obj).encode("utf-8"))

    def send_ping(self) -> None:
        self._send_frame(0x9, b"hb")

    def recv_json(self) -> dict[str, Any] | None:
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            data = self._recv_exact(length) if length else b""
            if masked:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise ConnectionError("WebSocket closed by server")
            self.last_rx_ts = time.monotonic()
            if opcode == 0x9:
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x1:
                return json.loads(data.decode("utf-8"))

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None


class OrderDedupStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._lock:
            con = sqlite3.connect(self.db_path, timeout=5.0)
            con.execute("PRAGMA journal_mode=WAL;")
            con.execute("PRAGMA busy_timeout=5000;")
            con.execute(
                "CREATE TABLE IF NOT EXISTS ws_notified_orders ("
                "order_id TEXT PRIMARY KEY, sub_account TEXT, symbol TEXT, event_type TEXT, notified_at TEXT)"
            )
            con.commit()
            con.close()

    def mark_if_new(self, order_id: str, sub_account: str, symbol: str, event_type: str) -> bool:
        with self._lock:
            con = sqlite3.connect(self.db_path, timeout=5.0)
            try:
                cur = con.execute(
                    "INSERT OR IGNORE INTO ws_notified_orders(order_id, sub_account, symbol, event_type, notified_at) VALUES(?,?,?,?,?)",
                    (order_id, sub_account, symbol, event_type, datetime.datetime.now(IST).isoformat()),
                )
                con.commit()
                return cur.rowcount == 1
            finally:
                con.close()


def handle_order_event(
    ev: dict[str, Any],
    sub_label: str,
    api_client: DeltaApiClient,
    notifier: TelegramNotifier,
    dedup: OrderDedupStore,
    log: logging.Logger,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """Process a single orders channel payload; deduplicate and trigger 0.95x trail on SL hit."""
    stop_type = str(ev.get("stop_order_type") or "")
    state = str(ev.get("state") or "")
    if stop_type not in ("stop_loss_order", "take_profit_order") or state != "closed":
        return None
    if ev.get("cancellation_reason"):
        return None

    oid = str(ev.get("id") or "")
    sym = str(ev.get("product_symbol") or "")
    if not oid or not sym:
        return None
    reason = "STOP-LOSS HIT" if stop_type == "stop_loss_order" else "TAKE-PROFIT HIT"
    if not dedup.mark_if_new(oid, sub_label, sym, reason):
        return None

    fill_px = ev.get("average_fill_price") or ev.get("limit_price") or ev.get("stop_price") or "N/A"
    pos_resp = api_client.request_private("GET", "/v2/positions/margined")
    open_legs = [
        p for p in (pos_resp.get("result") or [])
        if str(p.get("product_symbol") or "").startswith(("C-BTC-", "P-BTC-"))
        and int(float(p.get("size") or 0)) != 0
    ]
    rem_desc = ", ".join(f"{p.get('product_symbol')}:{p.get('size')}" for p in open_legs) if open_legs else "FLAT (0 open)"

    alert = (
        f"{'🛑' if reason == 'STOP-LOSS HIT' else '🎯'} *[{sub_label}] {reason}*\n"
        f"• Symbol: `{sym}`\n"
        f"• Fill Price: `${fill_px}`\n"
        f"• Remaining Open: `{rem_desc}`"
    )
    log.info(f"[{sub_label}] {reason}: {sym} @ {fill_px} | Remaining: {rem_desc}")
    if not dry_run:
        notifier.send_trade_alert(alert)

    if reason == "STOP-LOSS HIT" and len(open_legs) == 1:
        surv = open_legs[0]
        surv_sym = str(surv.get("product_symbol") or "")
        surv_pid = int(surv.get("product_id") or 0)
        surv_entry = float(surv.get("entry_price") or 0.0)
        surv_mark = float(surv.get("mark_price") or 0.0) if surv.get("mark_price") is not None else None
        if surv_pid and surv_entry > 0 and not dry_run:
            mgr = OrderManager(api_client, cost_trail_multiplier=0.95, dry_run=False)
            res = mgr.trail_surviving_leg_to_cost(
                stopped_leg_name=sym,
                surviving_leg_info={"id": surv_pid, "symbol": surv_sym, "tick_size": 0.5},
                surviving_entry_price=surv_entry,
                stopped_leg_info={"symbol": sym, "entry_price": fill_px, "sl_trigger": fill_px},
                current_mark_price=surv_mark,
            )
            log.info(f"[{sub_label}] 0.95x Trail Result: {res}")
            return {"reason": reason, "trail": res}
    return {"reason": reason, "remaining": rem_desc}


def _resolve_heartbeat_path() -> Path:
    termux_data = Path.home() / "server/data"
    if termux_data.exists():
        return termux_data / "ws_heartbeat.txt"
    return ROOT_DIR / "data/ws_heartbeat.txt"


def write_heartbeat_atomic(hb_path: Path, active_subs: list[str], now_epoch: float | None = None) -> None:
    """Atomically write epoch timestamp & active sub-accounts to ws_heartbeat.txt."""
    hb_path.parent.mkdir(parents=True, exist_ok=True)
    ts = now_epoch if now_epoch is not None else time.time()
    ist_str = datetime.datetime.fromtimestamp(ts, IST).isoformat()
    tmp_path = hb_path.with_suffix(".tmp")
    tmp_path.write_text(f"{int(ts)}|{ist_str}|{','.join(sorted(active_subs))}\n", encoding="utf-8")
    os.replace(tmp_path, hb_path)


def watch_subaccount(
    sub_label: str,
    env_path: Path,
    dedup: OrderDedupStore,
    log: logging.Logger,
    stop_event: threading.Event,
    dry_run: bool = False,
    rx_tracker: dict[str, float] | None = None,
    rx_lock: threading.Lock | None = None,
) -> None:
    kv = parse_env_file(env_path)
    api_key = kv.get("DELTA_API_KEY", "")
    api_secret = kv.get("DELTA_API_SECRET", "")
    base_url = kv.get("DELTA_BASE_URL", "https://cdn-ind.testnet.deltaex.org")
    if not api_key or not api_secret:
        log.warning(f"[{sub_label}] Missing API credentials in {env_path.name}; skipping watcher.")
        return

    for k in ("PROXY_HOST", "PROXY_PORT", "PROXY_USER", "PROXY_PASS"):
        if k in kv:
            os.environ[k] = kv[k]
    api_client = DeltaApiClient(api_key, api_secret, base_url)
    notifier = TelegramNotifier(
        bot_token=kv.get("TELEGRAM_BOT_TOKEN"),
        chat_id=kv.get("TELEGRAM_CHAT_ID"),
    )

    backoff = 2.0
    p_host = kv.get("PROXY_HOST", "").strip()
    p_port = int(kv.get("PROXY_PORT") or 0)
    p_user = kv.get("PROXY_USER", "").strip()
    p_pass = kv.get("PROXY_PASS", "").strip()
    while not stop_event.is_set():
        ws = StdlibWebSocketClient(
            DEFAULT_WS_HOST,
            DEFAULT_WS_PORT,
            proxy_host=p_host,
            proxy_port=p_port,
            proxy_user=p_user,
            proxy_pass=p_pass,
        )
        try:
            ws.connect()
            ws.send_json(build_ws_auth_payload(api_key, api_secret))
            authed = False
            last_ping = time.monotonic()
            while not stop_event.is_set():
                if (time.monotonic() - ws.last_rx_ts) > 60.0:
                    raise TimeoutError("Frozen WebSocket: no frame/pong received for > 60s")
                if (time.monotonic() - last_ping) >= 20.0:
                    ws.send_ping()
                    last_ping = time.monotonic()
                try:
                    msg = ws.recv_json()
                except TimeoutError:
                    if (time.monotonic() - ws.last_rx_ts) > 60.0:
                        raise TimeoutError("Frozen WebSocket: recv timeout & > 60s since last RX")
                    if authed and rx_tracker is not None and rx_lock is not None:
                        with rx_lock:
                            rx_tracker[sub_label] = time.time() - (time.monotonic() - ws.last_rx_ts)
                    continue
                if authed and rx_tracker is not None and rx_lock is not None:
                    with rx_lock:
                        rx_tracker[sub_label] = time.time()
                if not msg:
                    continue
                mtype = str(msg.get("type") or "")
                if mtype == "key-auth":
                    if msg.get("success") or (msg.get("payload") or {}).get("success"):
                        authed = True
                        backoff = 2.0
                        log.info(f"[{sub_label}] WS AUTH_OK on {DEFAULT_WS_HOST}")
                        ws.send_json(
                            {
                                "type": "subscribe",
                                "payload": {
                                    "channels": [
                                        {"name": "orders", "symbols": ["all"]},
                                        {"name": "positions", "symbols": ["all"]},
                                    ]
                                },
                            }
                        )
                    else:
                        raise RuntimeError(f"WS key-auth failed: {msg}")
                elif mtype == "subscriptions" or (mtype == "subscribe" and msg.get("success")):
                    log.info(f"[{sub_label}] WS SUBSCRIBED_OK (orders, positions)")
                elif mtype == "orders" and authed:
                    payload = msg.get("result") or msg.get("data") or msg
                    events = payload if isinstance(payload, list) else [payload]
                    for ev in events:
                        if isinstance(ev, dict):
                            handle_order_event(ev, sub_label, api_client, notifier, dedup, log, dry_run=dry_run)
        except Exception as exc:
            if stop_event.is_set():
                break
            log.warning(f"[{sub_label}] WS disconnected ({exc}); reconnecting in {backoff:.0f}s")
            stop_event.wait(backoff)
            backoff = min(60.0, backoff * 2.0)
        finally:
            ws.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Delta Demo Private WS SL/TP Notifier + 0.95x Trail")
    parser.add_argument("--dry-run", action="store_true", help="Auth & subscribe test without live order edits")
    parser.add_argument("--duration", type=int, default=0, help="Stop cleanly after N seconds (0 = forever)")
    args = parser.parse_args()

    log_dir = Path.home() / "server/logs" if (Path.home() / "server/logs").exists() else ROOT_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("delta_ws_trail")
    log.setLevel(logging.INFO)
    if not log.handlers:
        fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
        fh = RotatingFileHandler(log_dir / "delta_ws_trail.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        log.addHandler(fh)
        log.addHandler(sh)

    dedup = OrderDedupStore(_resolve_db_path())
    hb_path = _resolve_heartbeat_path()
    rx_tracker: dict[str, float] = {}
    rx_lock = threading.Lock()
    stop_event = threading.Event()
    threads = [
        threading.Thread(
            target=watch_subaccount,
            args=("S1/S3 (teststrategy123)", ROOT_DIR / ".env.sub123", dedup, log, stop_event, args.dry_run, rx_tracker, rx_lock),
            daemon=True,
        ),
        threading.Thread(
            target=watch_subaccount,
            args=("S2/S4 (teststrategy345)", ROOT_DIR / ".env", dedup, log, stop_event, args.dry_run, rx_tracker, rx_lock),
            daemon=True,
        ),
    ]
    for t in threads:
        t.start()

    last_hb_write = 0.0
    try:
        t_start = time.monotonic()
        while not stop_event.is_set():
            if args.duration > 0 and (time.monotonic() - t_start) >= args.duration:
                stop_event.set()
                break
            now_m = time.monotonic()
            if (now_m - last_hb_write) >= 15.0:
                now_e = time.time()
                with rx_lock:
                    fresh = [k for k, v in rx_tracker.items() if (now_e - v) < 60.0]
                if fresh and not args.dry_run:
                    write_heartbeat_atomic(hb_path, fresh, now_e)
                last_hb_write = now_m
            time.sleep(1.0)
    except KeyboardInterrupt:
        stop_event.set()
    for t in threads:
        t.join(timeout=3.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
