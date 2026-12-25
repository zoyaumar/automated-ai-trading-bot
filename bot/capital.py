"""Optional capital cap helpers for scoping risk/sizing to a fixed USD budget.

When `max_capital_usd` is configured (e.g. $300 on a $1,000 account):
- Profits above `max_capital_usd` stay outside the cap.
- Losses reduce effective equity via `max_capital_usd + (real_equity - baseline_equity)`.
- Effective equity is always clamped to `[0, min(real_equity, max_capital_usd)]`.
"""

from __future__ import annotations

import math
from typing import Any


def _num(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def _side(order: dict[str, Any]) -> str:
    return str(order.get("side") or "").lower().split(".")[-1]


def compute_exposure(
    positions: dict[str, dict[str, Any]],
    open_orders: list[dict[str, Any]],
) -> tuple[float, float]:
    """Return `(held_value, pending_buy_notional)` from broker positions and open orders."""
    held_value = 0.0
    for pos in positions.values():
        mv = pos.get("market_value")
        if mv is not None:
            held_value += abs(_num(mv))
        else:
            held_value += abs(_num(pos.get("qty")) * _num(pos.get("avg_entry_price")))

    pending_notional = 0.0
    for o in open_orders:
        if _side(o) != "buy":
            continue
        price = o.get("limit_price")
        if price is None:
            continue
        qty = _num(o.get("qty"))
        filled_qty = _num(o.get("filled_qty"))
        remaining = max(0.0, qty - filled_qty)
        pending_notional += remaining * _num(price)

    return held_value, pending_notional


def capped_equity(real_equity: float, cap_usd: float, baseline_equity: float) -> float:
    """Compute capped equity with profits excluded and losses tracked via delta."""
    delta = real_equity - baseline_equity
    raw = cap_usd + delta
    return max(0.0, min(real_equity, cap_usd, raw))


def apply_capital_cap(
    *,
    real_equity: float,
    real_cash: float,
    real_buying_power: float,
    positions: dict[str, dict[str, Any]],
    open_orders: list[dict[str, Any]],
    cap_usd: float,
    baseline_equity: float,
    daily_start_equity: float,
    high_water_mark: float,
) -> dict[str, float]:
    """Return capped equity/cash/buying_power/daily_start_equity/high_water_mark."""
    held_value, pending_notional = compute_exposure(positions, open_orders)
    eff_equity = capped_equity(real_equity, cap_usd, baseline_equity)
    # risk.check_cash_floor subtracts pending BUYs itself; do not double-subtract here.
    eff_cash = max(0.0, min(real_cash, eff_equity - held_value))
    # Alpaca buying_power already reserves pending BUYs; mirror that on the cap slice.
    eff_bp = max(0.0, min(real_buying_power, eff_equity - held_value - pending_notional))
    eff_hwm = max(high_water_mark, eff_equity)
    return {
        "equity": eff_equity,
        "cash": eff_cash,
        "buying_power": eff_bp,
        "daily_start_equity": daily_start_equity,
        "high_water_mark": eff_hwm,
        "held_value": held_value,
        "pending_notional": pending_notional,
    }
