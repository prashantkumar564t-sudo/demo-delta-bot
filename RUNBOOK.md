# RUNBOOK.md — `demo-delta-bot` Operations (Laptop & Termux)

## 1. Local Development & Testing (Windows)

```powershell
cd D:\00_WORKSPACE\01_PROJECTS\crypto_quant\demo-delta-bot
uv run --with ruff ruff check core/api_client.py services/order_manager.py cli_scheduler.py tests/test_smart_reference_engine.py
uv run --with pytest pytest tests/test_smart_reference_engine.py -v
```

CLI Entrypoints support `--sleeve {S1,S2,S3,S4}` and `--env-file`:
```powershell
uv run python cli_scheduler.py --once --dry-run --sleeve S2 --env-file .env
```

---

## 2. Termux Production Execution (`OPPO A3 Pro 5G` / `CPH2665`)

- **App Path:** `~/server/apps/demo-delta-bot/`
- **Supervisor:** `~/server/supervisor/bot_supervisor.py`
- **Wrapper (`flock -n`):** `~/server/scripts/run_demo_delta_bot.sh`
- **State DB (`WAL`):** `~/server/data/demo_delta_bot.db` (`daily_locks`, `monthly_proxy_usage`, `trade_audit_log`)
- **Audit CSV:** `~/server/logs/demo_trade_audit.csv`

### Manual Supervised Run
```bash
# Dry-run on S1 (teststrategy123)
~/server/scripts/run_demo_delta_bot.sh --dry-run --sleeve S1 --env-file .env.sub123 --lots 1000

# Live Demo on S2 (teststrategy345)
~/server/scripts/run_demo_delta_bot.sh --live --sleeve S2 --env-file .env --lots 1000
```

### Health & Log Inspection
```bash
tail -n 20 ~/server/logs/demo_delta_bot.log
tail -n 10 ~/server/logs/demo_trade_audit.csv
crontab -l | grep run_demo_delta_bot
tmux ls
```

**Security Rule:** Never print, log, or commit `.env` or `.env.sub123` contents. Only `~/server/start_server.sh` owns `termux-wake-lock`.
