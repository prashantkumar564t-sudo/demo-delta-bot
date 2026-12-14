#!/usr/bin/env python3
"""
cli_scheduler.py
Continuous 100% Python stdlib IST scheduler for demo-delta-bot on Termux/tmux.
- 09:58 IST: Triggers jobs.1_entry_job (Phase 1 warmup + 10:00 IST Phase 2 entry)
- 10:00-17:14 IST: Triggers jobs.3_monitor_job every 120s (Cost-to-Cost SL trail)
- 17:15 IST: Triggers jobs.2_exit_job (Guaranteed EOD square-off)
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys
import time
import traceback
from datetime import datetime

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from config.settings import load_env
from services.notifier import TelegramNotifier
from services.order_manager import append_demo_trade_audit_csv, build_demo_audit_row
from services.risk_guard import IST, log_bot_event


def run_scheduler(
    once: bool = False,
    dry_run: bool = False,
    sleeve_id: str = "S2",
    env_file: str = ".env",
) -> int:
    env_path = env_file if os.path.isabs(env_file) else os.path.join(ROOT_DIR, env_file)
    load_env(env_path, override=True)
    if dry_run:
        os.environ["DRY_RUN"] = "True"

    entry_mod = importlib.import_module("jobs.1_entry_job")
    exit_mod = importlib.import_module("jobs.2_exit_job")
    monitor_mod = importlib.import_module("jobs.3_monitor_job")

    last_entry_date: str | None = None
    last_exit_date: str | None = None
    last_monitor_ts = 0.0

    log_bot_event("scheduler", "INFO", "Started continuous IST strangle_bot scheduler", ROOT_DIR)

    while True:
        try:
            now = datetime.now(IST)
            today_str = now.strftime("%Y-%m-%d")
            hm = (now.hour, now.minute)

            # 1. Entry window: 09:58 to 10:01 IST (once per day)
            if (9, 58) <= hm <= (10, 1) and last_entry_date != today_str:
                last_entry_date = today_str
                log_bot_event("scheduler", "INFO", f"Triggering 1_entry_job for {today_str}", ROOT_DIR, ts=now)
                entry_mod.run()

            # 2. Monitor window: 10:00 to 17:14 IST (every 120s)
            elif (10, 0) <= hm <= (17, 14):
                if (time.monotonic() - last_monitor_ts) >= 120.0:
                    last_monitor_ts = time.monotonic()
                    monitor_mod.run()

            # 3. EOD Square-off: 17:15 to 17:20 IST (once per day)
            elif (17, 15) <= hm <= (17, 20) and last_exit_date != today_str:
                last_exit_date = today_str
                log_bot_event("scheduler", "INFO", f"Triggering 2_exit_job for {today_str}", ROOT_DIR, ts=now)
                exit_mod.run()

            if once:
                print(f"[CLI SCHEDULER] Completed single schedule check cycle at {now.isoformat()}. Exiting (--once).")
                return 0

        except KeyboardInterrupt:
            log_bot_event("scheduler", "INFO", "Scheduler stopped by user.", ROOT_DIR)
            return 130
        except Exception as exc:
            err_msg = f"Scheduler loop error: {exc}\n{traceback.format_exc()}"
            log_bot_event("scheduler", "ERROR", err_msg, ROOT_DIR)
            audit_row = build_demo_audit_row(
                None,
                "DRY_RUN" if dry_run else "LIVE",
                0.0,
                0,
                f"ERROR: {str(exc)[:120]}",
                sleeve_id=sleeve_id,
            )
            append_demo_trade_audit_csv(os.path.join(ROOT_DIR, "logs", "demo_trade_audit.csv"), audit_row)
            TelegramNotifier().send_system_error(f"🚨 *[{sleeve_id}] DEMO DELTA SCHEDULER ERROR*\n`{str(exc)[:250]}`")
            if once:
                return 1

        time.sleep(20)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Delta Alpha Strangle Bot — Master Continuous Scheduler CLI",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run scheduler in dry-run mode (propagating DRY_RUN=True to all spawned jobs).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Perform a single scheduler evaluation pass and exit immediately.",
    )
    parser.add_argument(
        "--sleeve",
        default="S2",
        choices=["S1", "S2", "S3", "S4"],
        help="Execution sleeve identifier (S1-S4).",
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help="Path to .env file (relative to project root or absolute).",
    )
    args = parser.parse_args()

    return run_scheduler(once=args.once, dry_run=args.dry_run, sleeve_id=args.sleeve, env_file=args.env_file)


if __name__ == "__main__":
    sys.exit(main())
