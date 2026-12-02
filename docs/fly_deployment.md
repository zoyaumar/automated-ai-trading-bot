# Fly.io Free Tier Deployment Guide

This guide covers deploying the automated AI trading bot to Fly.io's free tier (256MB shared CPU, 1GB volume).

## Prerequisites

- Fly.io account
- Alpaca paper/live credentials
- Finnhub API key (for news/earnings)
- Telegram bot token + chat ID (for notifications)
- LLM provider API key (Groq, NVIDIA, or compatible)

---

## 1. Install flyctl

### Windows (PowerShell)
```powershell
iwr https://fly.io/install.ps1 -useb | iex
```

### Mac/Linux
```bash
curl -L https://fly.io/install.sh | sh
```

Verify installation:
```bash
fly version
```

---

## 2. Login & Create App

```bash
cd C:\ZoyaProjects\automated-ai-trading-bot
fly auth login
fly launch --dockerfile Dockerfile --no-deploy
```

**Interactive prompts:**
- **App name**: Choose unique (e.g., `yourname-trading-bot`)
- **Region**: `iad` (Virginia - closest to Alpaca NYC)
- **Postgres**: No
- **Redis**: No
- **Deploy now**: No

This creates `fly.toml` in your project root.

---

## 3. Create Persistent Volume (for SQLite)

```bash
fly volumes create bot_data --size 1 --region iad
```

- **Size**: 1 GB (plenty for SQLite + logs)
- **Mount point**: `/data` (configured in Dockerfile/fly.toml)

---

## 4. Set Secrets (Required)

**Never commit secrets to git!** Use `fly secrets`:

```bash
# Alpaca (paper or live)
fly secrets set ALPACA_PAPER_KEY=xxx ALPACA_PAPER_SECRET=yyy
# For live: ALPACA_LIVE_KEY / ALPACA_LIVE_SECRET

# Finnhub (news + earnings)
fly secrets set FINNHUB_API_KEY=xxx

# Telegram notifications
fly secrets set TELEGRAM_BOT_TOKEN=xxx TELEGRAM_CHAT_ID=xxx

# Optional: Heartbeat monitoring (healthchecks.io, betterstack, etc.)
fly secrets set HEARTBEAT_URL=https://hc-ping.com/your-uuid

# LLM Provider (at least one)
fly secrets set GROQ_API_KEY=xxx
# OR
fly secrets set NVIDIA_API_KEY=xxx
# OR for OpenAI-compatible
fly secrets set OPENAI_API_KEY=xxx OPENAI_BASE_URL=https://api.openai.com/v1
```

**List secrets:**
```bash
fly secrets list
```

---

## 5. Configure fly.toml

Update the generated `fly.toml`:

```toml
app = "yourname-trading-bot"
primary_region = "iad"

[build]
  dockerfile = "Dockerfile"

[env]
  PYTHONUNBUFFERED = "1"

[processes]
  bot = "python -m bot.main"

[mounts]
  source = "bot_data"
  destination = "/data"

[vm]
  size = "shared-cpu-1x"
  memory = "256mb"   # Free tier limit
  cpus = 1

# Auto-restart on crash, OOM, or host maintenance
[experimental]
  auto_rollback = true
```

**Key settings explained:**
- `memory = "256mb"` — Free tier limit. Upgrade to 512mb (~$3.88/mo) if needed.
- `auto_rollback = true` — Auto-reverts bad deploys.
- `mounts` — Persists SQLite at `/data/bot.db` across restarts.

---

## 6. Deploy

```bash
fly deploy
```

**Watch logs in real-time:**
```bash
fly logs -f
```

**Check status:**
```bash
fly status
fly machines list
```

---

## 7. Verify It's Running

```bash
# SSH into the machine
fly ssh console

# Inside container:
ps aux | head -20
df -h /data
python -c "import psutil; print(f'RSS: {psutil.Process().memory_info().rss/1024/1024:.1f} MB')"
```

---

## 8. Monitoring & Alerts (Critical for Trading)

### Heartbeat Monitoring
Set up **healthchecks.io** (free) or **BetterStack**:
1. Create a check → get ping URL
2. Add to secrets: `HEARTBEAT_URL=https://hc-ping.com/your-uuid`
3. Bot pings every 5 min (configurable); alert fires after 15 min silence.

### Fly Alerts
```bash
# CPU alert
fly alerts create --type=cpu --threshold=90

# Memory alert (if > 200MB on 256MB machine)
fly alerts create --type=memory --threshold=200

# Machine down
fly alerts create --type=machine_down
```

### Logs
```bash
# Live tail
fly logs -f

# Last 100 lines
fly logs -n 100
```

---

## 9. Config.yaml for Free Tier

Ensure `config.yaml` has appropriate limits:

```yaml
mode: paper  # or live
cycle_minutes: 5
watchlist:
  - AAPL
  - MSFT
  - NVDA
  - AMZN
  - SPY
  - QQQ

execution:
  entry_limit_buffer_pct: 0.1

risk:
  max_risk_per_trade_pct: 2
  max_position_pct: 15
  max_open_positions: 5
  max_total_open_risk_pct: 4
  min_confidence: 0.5
  scale_by_confidence: true
  min_stop_atr_multiple: 1.5
  max_stop_pct: 8
  min_reward_to_risk: 1.5
  daily_loss_limit_pct: 5
  max_drawdown_pct: 15
  min_cash_pct: 15

timing:
  skip_first_minutes: 15
  skip_last_minutes: 30
  max_data_age_seconds: 120
  earnings_skip_trading_days: 1
  max_spread_pct: 1.0
  max_price_deviation_pct: 2.0

news:
  headlines_enabled: true
  earnings_filter_enabled: true

monitoring:
  heartbeat_minutes: 5
  alert_after_minutes: 15

llm:
  max_calls_per_day: 100
  timeout_seconds: 60
  providers:
    - name: groq
      provider: openai_compat
      base_url: https://api.groq.com/openai/v1
      model: llama-3.1-70b-versatile
      api_key_env: GROQ_API_KEY
    # Or NVIDIA:
    # - name: nvidia
    #   provider: openai_compat
    #   base_url: https://integrate.api.nvidia.com/v1
    #   model: nemotron-3-ultra
    #   api_key_env: NVIDIA_API_KEY
```

---

## 10. One-Command Deploy (After Initial Setup)

```bash
cd C:\ZoyaProjects\automated-ai-trading-bot && fly deploy && fly logs -f
```

---

## 11. If 256MB Fails (OOM)

**Symptoms:** Machine restarts, logs show "OOMKilled" or memory errors.

```bash
# Option 1: Upgrade to 512MB (~$3.88/mo)
fly scale memory 512

# Option 2: Edit fly.toml then redeploy
# vm.memory = "512mb"
fly deploy
```

**Cost at 512MB:** ~$3.88/mo + $0.15 volume = **~$4.03/mo** (under $5).

---

## 12. Useful Commands Reference

| Task | Command |
|------|---------|
| View logs | `fly logs -f` |
| SSH into container | `fly ssh console` |
| Restart bot | `fly machines restart <id>` |
| Scale memory | `fly scale memory 512` |
| Update secret | `fly secrets set KEY=newval` |
| View secrets | `fly secrets list` |
| Check volume | `fly volumes list` |
| Machine status | `fly machines list` |
| Rollback deploy | `fly releases list` then `fly releases rollback <version>` |

---

## 12. Troubleshooting

| Issue | Fix |
|-------|-----|
| `sqlite3.OperationalError: database is locked` | Ensure only one bot process; check WAL mode enabled |
| `ModuleNotFoundError` in logs | Rebuild: `fly deploy --build-only && fly deploy` |
| Bot doesn't start | Check `fly logs` for Python errors; verify `fly.toml` process command |
| WebSocket disconnects | Verify `websocket_healthy` logic; increase `max_data_age_seconds` |
| Earnings unknown | Verify `FINNHUB_API_KEY` set; check `fly logs` for Finnhub errors |

---

## 13. Security Checklist

- [ ] No `.env` or secrets in git
- [ ] All secrets via `fly secrets`
- [ ] `config.yaml` has no hardcoded keys
- [ ] `data/bot.db` NOT in repo (`.gitignore`)
- [ ] Telegram `allowed_user_id` set (restrict commands to you)
- [ ] Alpaca paper mode verified before live
- [ ] Heartbeat monitoring configured

---

## 14. Cost Summary (Free Tier)

| Resource | Free Tier | Paid Upgrade |
|----------|-----------|--------------|
| VM (shared-cpu-1x, 256MB) | **$0** (3 VMs) | $1.94/mo per 256MB |
| VM (shared-cpu-1x, 512MB) | — | $3.88/mo |
| Volume (1GB) | **$0.15/mo** | $0.15/mo/GB |
| **Total (256MB + 1GB vol)** | **$0.15/mo** | — |
| **Total (512MB + 1GB vol)** | — | **~$4.03/mo** |

---

## 15. Next Steps After Deploy

1. **Verify bot starts** — `fly logs -f` shows "Bot started"
2. **Test commands** — Send `/stop`, `/resume`, `/flatten` in Telegram
3. **Monitor first cycle** — Watch risk validator approve/reject
4. **Set up Grafana/Prometheus** (optional) — Fly has built-in metrics at `fly.io/metrics`
5. **Schedule weekly log review** — Check `fly logs -n 1000` for patterns

---

*Last updated: 2024. Run `fly version` and check Fly.io docs for latest changes.*