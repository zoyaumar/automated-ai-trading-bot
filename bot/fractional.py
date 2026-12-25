"""Fractional share helpers: rounding, IDs, EOD force-close, and stop management.

Only intraday hold mode is supported: fractional positions are covered by a
broker-side DAY SELL STOP during market hours, take-profit is monitored
client-side, and open fractional positions are force-closed before market close.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import datetime, time as dtime
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any

from alpaca.common.exceptions import APIError
from alpaca.trading.enums import TimeInForce
from requests.exceptions import RequestException

logger = logging.getLogger(__name__)

QTY_TOLERANCE = 1e-6
STOP_CLEAR_POLL_ATTEMPTS = 10
STOP_CLEAR_POLL_INTERVAL = 0.3
EARLY_CLOSE_BUFFER_MINUTES = 10


def _to_decimal(value: float | int | Decimal) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def is_fractional_qty(qty: float | int | Decimal) -> bool:
    """Return True if qty is positive and has a non-zero fractional part."""
    try:
        q = _to_decimal(qty)
    except (InvalidOperation, ValueError, TypeError):
        return False
    return q > 0 and q != q.to_integral_value()


def is_sub_one_qty(qty: float | int | Decimal) -> bool:
    """Return True if 0 < qty < 1."""
    try:
        q = _to_decimal(qty)
    except (InvalidOperation, ValueError, TypeError):
        return False
    return Decimal("0") < q < Decimal("1")


def floor_qty(qty: float | int | Decimal, decimals: int = 4) -> float:
    """Floor qty down to `decimals` decimal places (never rounds up)."""
    if decimals < 0 or decimals > 9:
        raise ValueError(f"decimals must be between 0 and 9, got {decimals}")
    q = _to_decimal(qty)
    if q <= 0:
        return 0.0
    quant = Decimal(1).scaleb(-decimals)
    return float(q.quantize(quant, rounding=ROUND_DOWN))


def stop_client_order_id(mode: str, buy_coid: str, ticker: str, fill_seq: int) -> str:
    """Deterministic client_order_id for a fractional stop order (<= 48 chars)."""
    digest = hashlib.sha256(buy_coid.encode("utf-8")).hexdigest()[:8]
    sym = ticker.strip().upper()[:10]
    return f"{mode}-fsl-{sym}-{digest}-f{fill_seq}"


def is_past_force_close(
    now_et: datetime,
    force_close_time_et: str = "15:50",
    close_time_et: str | None = None,
) -> bool:
    """Return True if `now_et` is at or after the intraday fractional force-close time.

    On early-close days (e.g. 13:00 ET), uses 10 minutes before the early close if
    that is earlier than the configured `force_close_time_et`.
    """
    hh, mm = (int(x) for x in force_close_time_et.split(":"))
    cutoff_minutes = hh * 60 + mm

    if close_time_et:
        try:
            ch, cm = (int(x) for x in close_time_et.split(":"))
            early_cutoff = max(0, ch * 60 + cm - EARLY_CLOSE_BUFFER_MINUTES)
            cutoff_minutes = min(cutoff_minutes, early_cutoff)
        except ValueError:
            pass

    cutoff_time = dtime(cutoff_minutes // 60, cutoff_minutes % 60)
    return now_et.time() >= cutoff_time


@dataclass
class StopSyncResult:
    ok: bool
    action: str  # covered | submitted | replaced | canceled_resubmitted | failed
    fill_seq: int
    client_order_id: str | None = None
    error: str | None = None


def _wait_stops_clear(broker: Any, symbol: str) -> bool:
    for _ in range(STOP_CLEAR_POLL_ATTEMPTS):
        if not broker.get_open_stop_orders(symbol):
            return True
        time.sleep(STOP_CLEAR_POLL_INTERVAL)
    return False


def ensure_fractional_stop(
    broker: Any,
    mode: str,
    symbol: str,
    buy_coid: str,
    filled_qty: float,
    stop_price: float,
    prev_fill_seq: int = 0,
    qty_decimals: int = 4,
) -> StopSyncResult:
    """Ensure a DAY SELL STOP covers the full `filled_qty` of a fractional position.

    On partial fills where an existing stop covers less than `filled_qty`, attempts
    an atomic replace_stop_order(new_qty=filled_qty); if replace fails, cancels the
    old stop, waits until clear, and submits a fresh DAY SELL STOP.
    """
    target_qty = floor_qty(filled_qty, qty_decimals)
    if target_qty <= 0:
        return StopSyncResult(
            ok=False, action="failed", fill_seq=prev_fill_seq, error="filled_qty <= 0"
        )

    open_stops = broker.get_open_stop_orders(symbol)
    covered_qty = sum(
        max(0.0, float(o.get("qty") or 0.0) - float(o.get("filled_qty") or 0.0))
        for o in open_stops
    )
    if covered_qty >= target_qty - QTY_TOLERANCE:
        return StopSyncResult(ok=True, action="covered", fill_seq=prev_fill_seq)

    next_seq = prev_fill_seq + 1
    coid = stop_client_order_id(mode, buy_coid, symbol, next_seq)

    if not open_stops:
        try:
            broker.submit_stop_order(
                symbol=symbol,
                qty=target_qty,
                stop_price=stop_price,
                client_order_id=coid,
                time_in_force=TimeInForce.DAY,
            )
            return StopSyncResult(
                ok=True, action="submitted", fill_seq=next_seq, client_order_id=coid
            )
        except (APIError, RequestException, ValueError, RuntimeError) as exc:
            logger.error("Failed to submit fractional DAY stop for %s: %s", symbol, exc)
            return StopSyncResult(
                ok=False, action="failed", fill_seq=prev_fill_seq, error=str(exc)
            )

    # Grow existing single stop atomically if possible.
    if len(open_stops) == 1:
        existing = open_stops[0]
        try:
            broker.replace_stop_order(
                order_id=str(existing["id"]),
                new_stop_price=stop_price,
                new_qty=target_qty,
                client_order_id=coid,
            )
            return StopSyncResult(
                ok=True, action="replaced", fill_seq=next_seq, client_order_id=coid
            )
        except (APIError, RequestException, ValueError, RuntimeError) as exc:
            logger.warning(
                "Could not replace fractional stop %s for %s to qty=%s (%s); falling back to cancel+resubmit",
                existing.get("id"),
                symbol,
                target_qty,
                exc,
            )

    # Fallback (or multiple under-sized stops): cancel all, wait until clear, resubmit.
    for existing in open_stops:
        try:
            broker.cancel_order(str(existing["id"]))
        except (APIError, RequestException) as exc:
            logger.warning("Failed to cancel under-sized stop %s for %s: %s", existing.get("id"), symbol, exc)

    if not _wait_stops_clear(broker, symbol):
        return StopSyncResult(
            ok=False,
            action="failed",
            fill_seq=prev_fill_seq,
            error=f"Old stop order(s) for {symbol} did not clear before resubmit",
        )

    resubmit_coid = f"{coid}r"
    try:
        broker.submit_stop_order(
            symbol=symbol,
            qty=target_qty,
            stop_price=stop_price,
            client_order_id=resubmit_coid,
            time_in_force=TimeInForce.DAY,
        )
        return StopSyncResult(
            ok=True,
            action="canceled_resubmitted",
            fill_seq=next_seq,
            client_order_id=resubmit_coid,
        )
    except (APIError, RequestException, ValueError, RuntimeError) as exc:
        logger.error("Fallback resubmit of fractional DAY stop failed for %s: %s", symbol, exc)
        return StopSyncResult(
            ok=False, action="failed", fill_seq=prev_fill_seq, error=str(exc)
        )
