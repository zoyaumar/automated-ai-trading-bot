"""Market-hours smoke test for Alpaca fractional DAY entry + stop + replace.

Run during regular market hours before setting allow_fractional_shares: true:
    python scripts/smoke_test_fractional.py --symbol AAPL --dollars 5

Steps:
1. Verify market is open and symbol is fractionable.
2. Buy ~$5 (fractional qty < 1) via simple DAY limit order near the ask.
3. Wait for fill and attach a DAY SELL STOP for exact filled_qty.
4. Call replace_order_by_id on the live fractional stop.
5. Always clean up by cancelling open orders and closing the test position.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import uuid
from decimal import Decimal, ROUND_DOWN
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT))

from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockLatestQuoteRequest
from alpaca.trading.enums import OrderSide, TimeInForce

from bot.broker import Broker, _round_price


def _wait_for_fill(broker: Broker, client_order_id: str, timeout_s: float = 30.0) -> float:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        order = broker.get_order_by_client_id(client_order_id)
        status = str(getattr(getattr(order, "status", None), "value", order.status)).lower()
        filled_qty = float(getattr(order, "filled_qty", None) or 0.0)
        if status == "filled" and filled_qty > 0:
            return filled_qty
        if status in ("canceled", "expired", "rejected"):
            raise RuntimeError(f"Entry order ended with status={status}, filled_qty={filled_qty}")
        time.sleep(1.0)
    raise TimeoutError(f"Entry order {client_order_id} did not fill within {timeout_s}s")


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke-test fractional DAY buy/stop/replace on Alpaca paper.")
    parser.add_argument("--symbol", default="AAPL", help="Fractionable ticker (default: AAPL)")
    parser.add_argument("--dollars", type=float, default=5.0, help="Target order notional in USD (default: 5.0)")
    args = parser.parse_args()

    key = os.environ.get("ALPACA_PAPER_KEY", "").strip()
    secret = os.environ.get("ALPACA_PAPER_SECRET", "").strip()
    if not key or not secret:
        print("ERROR: ALPACA_PAPER_KEY and ALPACA_PAPER_SECRET are required in .env")
        return 1

    symbol = args.symbol.upper()
    broker = Broker(key, secret, paper=True)
    data = StockHistoricalDataClient(key, secret)

    clock = broker.get_clock()
    if not clock.is_open:
        print(f"SKIP: Market is closed (next open: {clock.next_open}). Run this during market hours.")
        return 2

    if not broker.is_fractionable(symbol):
        print(f"FAIL: {symbol} is not fractionable")
        return 1

    existing = broker.get_account().positions
    if symbol in existing:
        print(f"ABORT: Existing position in {symbol} ({existing[symbol]['qty']} shares). Pick another symbol.")
        return 1

    quote = data.get_stock_latest_quote(StockLatestQuoteRequest(symbol_or_symbols=symbol))[symbol]
    ask = float(quote.ask_price)
    if ask <= 0:
        print(f"FAIL: Invalid ask price for {symbol}: {ask}")
        return 1

    raw_qty = Decimal(str(args.dollars)) / Decimal(str(ask))
    qty = float(raw_qty.quantize(Decimal("0.0001"), rounding=ROUND_DOWN))
    if not (0 < qty < 1):
        print(f"FAIL: Computed qty={qty} for ${args.dollars} @ ${ask:.2f} is not in (0, 1)")
        return 1

    entry_price = _round_price(ask * 1.005)
    stop_price_1 = _round_price(ask * 0.95)
    stop_price_2 = _round_price(ask * 0.94)
    tag = uuid.uuid4().hex[:8]
    buy_coid = f"smoke-frac-buy-{symbol}-{tag}"
    stop_coid = f"smoke-frac-sl-{symbol}-{tag}-f1"

    print(f"1. Submitting DAY LIMIT BUY {symbol} qty={qty} @ ${entry_price:.2f} (~${qty * entry_price:.2f})...")
    bought = False
    try:
        broker.submit_limit_order(
            symbol=symbol,
            qty=qty,
            side=OrderSide.BUY,
            limit_price=entry_price,
            client_order_id=buy_coid,
            time_in_force=TimeInForce.DAY,
        )
        bought = True
        filled_qty = _wait_for_fill(broker, buy_coid, timeout_s=30.0)
        print(f"   PASS: Filled exact qty={filled_qty}")

        print(f"2. Submitting DAY SELL STOP {symbol} qty={filled_qty} @ ${stop_price_1:.2f}...")
        stop_order = broker.submit_stop_order(
            symbol=symbol,
            qty=filled_qty,
            stop_price=stop_price_1,
            client_order_id=stop_coid,
            time_in_force=TimeInForce.DAY,
        )
        print(f"   PASS: Stop accepted (id={stop_order.id}, status={stop_order.status})")

        print(f"3. Calling replace_order_by_id on stop {stop_order.id} -> stop_price=${stop_price_2:.2f}...")
        replaced = broker.replace_stop_order(
            str(stop_order.id),
            new_stop_price=stop_price_2,
            client_order_id=f"smoke-frac-sl-{symbol}-{tag}-r1",
        )
        print(f"   PASS: replace_order_by_id accepted (id={replaced.id}, status={replaced.status})")
        print("\nSMOKE TEST PASSED")
        return 0
    except Exception as exc:
        print(f"\nSMOKE TEST FAILED: {type(exc).__name__}: {exc}")
        return 1
    finally:
        if bought:
            print("\n4. Cleaning up...")
            try:
                acct = broker.get_account()
                if symbol in acct.positions:
                    broker.close_position(symbol)
                    print(f"   Closed position {symbol}")
                else:
                    for o in acct.open_orders:
                        if o["symbol"] == symbol:
                            broker.cancel_order(o["id"])
                            print(f"   Cancelled open order {o['id']}")
            except Exception as cleanup_exc:
                print(f"   CLEANUP ERROR (check Alpaca paper manually!): {cleanup_exc}")


if __name__ == "__main__":
    raise SystemExit(main())
