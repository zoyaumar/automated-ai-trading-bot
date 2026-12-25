# Capital Cap Plan (`max_capital_usd`)

## Goal

Allow setting an optional dollar cap (e.g., `max_capital_usd: 300` on a \$1,000 live account).

- When **unset / `null`** (default): zero behavior change — bot uses full Alpaca equity, cash, buying power, and history.
- When **set**: all risk percentages, sizing, exposure checks, cash floor, daily loss limit, drawdown kill switch, and prompt risk budget treat the capped budget as the max instead of the full account.

## Config

Add an optional field in `config.yaml` and `BotConfig` (config.py):

```yaml
max_capital_usd: null    # null = use full account; e.g. 300 caps bot to $300
```

Validate `max_capital_usd is None or max_capital_usd > 0`.

## Effective Account Snapshot Mapping

Centralize capping in one pure helper (applied inside `TradingBot._account_snapshot()` in main.py, so every downstream check in risk.py and `_calculate_risk_budget()` uses it automatically with zero duplicate math:

| Field | Unset (`null`) | Set (e.g., `$300` on `$1,000` account) |
|---|---|---|
| `equity` | `real_equity` | `min(real_equity, cap_equity)` *(see Open Questions on P&L tracking)* |
| `cash` | `real_cash` | `min(real_cash, max(0, cap_equity - held_value))` *(risk.py subtracts pending BUYs itself)* |
| `buying_power` | `real_buying_power` | `min(real_buying_power, max(0, cap_equity - held_value - pending_buy_notional))` |
| `daily_start_equity` | `acct.last_equity` | Bot's scoped start-of-day capped equity (not raw `acct.last_equity`) |
| `high_water_mark` | Persisted HWM / Alpaca history | Persisted scoped HWM initialized from `cap_equity` (never raw Alpaca history) |

### Example at `$300` cap (`max_capital_usd: 300`)
- `max_risk_per_trade_pct` (2%) → **\$6.00** (not \$20)
- `max_position_pct` (15%) → **\$45.00** (not \$150)
- `min_cash_pct` (15%) → **\$45.00** (not \$150)
- `max_total_open_risk_pct` (25%) → **\$75.00** (not \$250)
- No-margin exposure cap (`total_exposure <= equity`) → **\$300.00** (not \$1,000)
- `daily_loss_limit_pct` (5%) → **\$15.00** (not \$50)
- `max_drawdown_pct` (15%) → **\$45.00** (not \$150)

## Critical Edge Cases

1. **Drawdown & daily loss must still work (avoid the "blind kill switch" bug):**
   - If `effective_equity` were hardcoded to `min(real_equity, 300)` when the account holds \$1,000, losing \$30 leaves `real_equity = 970` → `min(970, 300)` still returns `300`, so drawdown would read **0%** until the account drops below \$300!
   - **Fix:** Track the bot's own `cap_equity` using its baseline delta:
     - Store `capital_cap_value` + `capital_cap_baseline_equity` + `capital_cap_day_start` (per ET date) in `bot_state` (only if the bot is the sole trader on the account — see Open Question #2).
     - `raw_bot_equity = max_capital_usd + (real_equity - baseline_real_equity)`
     - Losses reduce `cap_equity` directly so daily loss and drawdown fire accurately on the \$300 slice.
2. **HWM initialization (main.py):**
   - Never call `get_portfolio_history()` to seed HWM when `max_capital_usd` is set (otherwise a \$1,000 history peak triggers an instant 70% false drawdown halt against a \$300 cap).
3. **Config value changes:**
   - If `max_capital_usd` changes between restarts, detect the mismatch against `bot_state["capital_cap_value"]`, log it clearly, and re-baseline (unless current exposure already exceeds the new lower cap — then pause/alert).
4. **Real-account safety clamp:**
   - If `real_equity < max_capital_usd` (e.g., user withdrew funds) or `real_cash` is below remaining budget, always clamp down to real Alpaca values so orders never exceed actual money.
5. **Observability:**
   - Log startup with both `mode`, `real_equity`, and `max_capital_usd`.
   - Show both capped budget and real equity in Telegram `/positions` and daily summary.

## Affected Files (When Implementing)

- config.py & config.yaml — add optional `max_capital_usd`.
- broker.py — no API changes needed (already returns real values).
- main.py — pure cap helper, apply in `_account_snapshot()`, scope `_ensure_high_water_mark()`, `_check_drawdown_halt()`, `_maybe_send_daily_summary()`, and `/positions`.
- risk.py — no logic changes needed if `AccountSnapshot` is capped cleanly (verify `check_cash_floor` and `check_buying_power` don't double-count pending BUYs).
- `tests/test_capital_cap.py` — unit tests for cap unset vs set, scaling of every risk %, loss/drawdown firing inside a larger account, real-cash clamping, config change re-baselining, and HWM isolation.

## Decisions Applied

1. **Profits stay outside the cap:** `effective_equity = max(0, min(real_equity, max_capital_usd, max_capital_usd + (real_equity - baseline_real_equity)))`.
2. **P&L tracking:** Uses `real_equity - baseline_real_equity` so losses reduce the capped budget and trigger daily-loss / drawdown limits accurately.
3. **Modes:** Applies in both `paper` and `live` modes whenever `max_capital_usd` is set.
4. **Config changes:** Changing `max_capital_usd` automatically re-baselines HWM and start-of-day equity; if current exposure exceeds a lowered cap, the bot pauses new entries and alerts until positions are closed.
