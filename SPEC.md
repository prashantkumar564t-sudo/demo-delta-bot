# SPEC.md — `demo-delta-bot` (Smart Reference Execution Engine)

**Repository:** `https://github.com/prashantkumar564t-sudo/demo-delta-bot`  
**Target Exchange:** Delta Exchange India Demo Testnet (`https://cdn-ind.testnet.deltaex.org`)  
**Unit Standard:** `1 Lot = 0.001 BTC` (`1,000 Lots = 1.000 BTC`)  
**Dependencies:** Zero external runtime dependencies (100% Python Standard Library)

---

## 1. Core Execution & Safety Architecture

1. **Split-Routing (`core/api_client.py`):**
   - Public market calls (`GET /v2/tickers`, `GET /v2/l2orderbook`) use `direct_opener` (`0` proxy bytes).
   - Private authenticated calls (`/v2/wallet/balances`, `/v2/positions/margined`, `/v2/orders`, `/v2/orders/bracket`) use `proxy_opener` (Webshare Static IP) and accumulate `proxy_bytes_used` against an `850 MB/month` soft cap.
2. **Uncached Clock Drift & Retry Guards:**
   - `check_clock_drift(5.0)` appends `?_t=<epoch_ms>` and adjusts for `Age` headers to prevent CloudFront cache false-positives.
   - HTTP `429` responses back off using `X-RATE-LIMIT-RESET` (ms).
   - Termux supervisor retries transient `502/503/504` gateway errors `3` times (`5s, 10s, 15s`).
3. **Active-Position Skip Guard (`No Position Stacking`):**
   - Queries `GET /v2/positions/margined` before every entry. If any `C-BTC-*` or `P-BTC-*` contract has `size != 0`, aborts immediately with `SKIPPED_ACTIVE_POSITION`, logs open positions, and preserves existing `TP/SL` brackets.
4. **Dynamic L1 Slicing & Brackets (`services/order_manager.py`):**
   - `wait_for_liquid_spread()` (`300s` max, `5s` poll, `Spread <= $50/BTC`).
   - `safe_slice = min(rem, int(0.75 * min_l1_lots), 500)` with `10s` cooldown.
   - Per slice: `post_only` limit + `edit_order` re-peg -> `IOC` -> `MKT_TOPUP` for `100%` CE/PE quantity parity.
   - Post-fill `POST /v2/orders/bracket` (`mark_price`, `SL = 2.0x` market, `TP = 50%` limit).

---

## 2. 4-Sleeve Multi-Account Schedule (`1,000` Lots = `1.0 BTC` each)

| Sleeve | Cron Schedule (IST) | Effective Time | Sub-Account | `.env` File |
| :--- | :--- | :---: | :--- | :--- |
| **S1** | `28 09 * * * sleep 123` | `09:30:03` | `teststrategy123` (`id: 24746785`) | `.env.sub123` |
| **S2** | `58 11 * * * sleep 123` | `12:00:03` | `teststrategy345` (`id: 45630851`) | `.env` |
| **S3** | `28 15 * * * sleep 123` | `15:30:03` | `teststrategy123` (`id: 24746785`) | `.env.sub123` |
| **S4** | `58 17 * * * sleep 123` | `18:00:03` | `teststrategy345` (`id: 45630851`) | `.env` |

---

## 3. Structured Audit Schema (`logs/demo_trade_audit.csv` & `trade_audit_log`)

`timestamp_ist, sleeve_id, mode, spot_price, ce_symbol, ce_filled_lots, ce_vwap_fill, ce_sl, ce_tp, ce_bracket_ok, pe_symbol, pe_filled_lots, pe_vwap_fill, pe_sl, pe_tp, pe_bracket_ok, fill_stages, proxy_bytes_used, status`
