# Fractional Shares Plan

Verified on Alpaca paper API (`alpaca-py` 0.45.0, including while the market was closed while whole-share brackets were accepted):

- Rejected for fractional qty: `BRACKET` (`DAY`/`GTC`), `OTO`, `OCO`, `LIMIT GTC`, `STOP GTC` (`order_class=simple` and `DAY` only).
- Accepted for fractional qty: simple `LIMIT`/`STOP` with `DAY` (all 15 watchlist symbols are `fractionable=True`).
- Separate `SELL STOP` + `SELL LIMIT` cannot rest concurrently on the same fractional shares because `OCO` is unsupported and the first sell locks `held_for_orders`.

## Sizing & Routing

1. **Whole shares (`shares >= 1`):** Floor to an integer and drop the remainder (`1.6` → `1`). Submit a `GTC` bracket order as today. Never submit a non-integer qty above `1`.
2. **Fractional shares (`0 < shares < 1`):** Only when `execution.allow_fractional_shares: true` (default `true`; when `false`, sizes below `1` are skipped and logged). Use the fractional flow: simple `DAY` limit `BUY`, then a `DAY` `SELL STOP` for the exact filled qty.
3. **Minimum notional:** If `shares * entry < execution.min_order_notional_usd` (default `1.0`), skip the trade and log why.
4. **Rounding:** Round fractional qty **down** to `execution.fractional_qty_decimals` (default `4`), never up.
5. **Asset check:** Call `is_fractionable(symbol)` before any fractional order and fail closed if `False`.

## Smoke Test Gate (Run First During Market Hours)

Before enabling `allow_fractional_shares: true` for normal trading, run smoke_test_fractional.py during market hours:

1. Buy ~$5 of a fractionable stock (`AAPL` by default).
2. Attach a `DAY` `SELL STOP` for the exact filled qty.
3. Call `replace_order_by_id` on that live stop.
4. Clean up (cancel stop and close position). Stop and fix before enabling if step 3 fails.

## Hold Mode (`execution.fractional_hold_mode`)

### `intraday` *(implemented now)*
- Force-close any open fractional position at `execution.fractional_force_close_time_et` (default `15:50` ET, or 10 minutes before an early close).
- The `DAY` stop covers downside until then. No renewal logic needed, and no overnight/weekend exposure.
- Send a Telegram alert if the close fails.

### `overnight` *(deferred — only build if intraday is too restrictive)*
- Renew the `DAY` stop at 9:30 ET before safety checks, LLM cycle, and new entries.
- Compute open risk from DB stop prices, not live orders.
- If current price is already at or below the stop at renewal, close at market instead of placing a stop.
- Treat a missing stop as expected-expired only when Alpaca reports status `expired` at or after the close; anything else still pauses the bot and alerts.
- If renewal fails, emergency-close and alert.
- **Exposure note:** No broker-side stop rests between market close and 9:30 ET renewal (~65 hours from Friday 16:00 ET close to Monday 09:30 ET open).

## Rules for Both Modes

- **Partial fills:** Stop must cover total `filled_qty`. On each new fill, grow the stop (atomic `replace_order_by_id`, falling back to cancel → wait clear → resubmit if replace fails) using deterministic `client_order_id` values with a fill counter.
- **Take-profit (client-side):** Monitor every `execution.fractional_monitor_seconds` (default `12`s) during market hours using WebSocket quotes (skip stale quotes). When `bid_price >= target_price`, cancel the stop, wait until clear, and close the position.
- **Fast fill check:** Poll `_sync_orders()` on the same 10–15s interval only while an unfilled/partially filled fractional `BUY` is open (0 extra REST calls when idle).
