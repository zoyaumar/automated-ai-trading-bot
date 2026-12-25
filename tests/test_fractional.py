"""Tests for intraday fractional shares support."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from alpaca.trading.enums import OrderSide, TimeInForce

from bot.broker import Broker
from bot.config import ExecutionConfig, Settings
from bot.fractional import (
    ensure_fractional_stop,
    floor_qty,
    is_fractional_qty,
    is_past_force_close,
    is_sub_one_qty,
    stop_client_order_id,
)
from bot.main import TradingBot
from bot.notify import _fmt_qty
from bot.risk import Decision, Proposal, size_position
from bot.store import Store

ET = ZoneInfo("America/New_York")


def _make_bot(tmp_path: Path, allow_fractional: bool = True) -> TradingBot:
    bot = TradingBot.__new__(TradingBot)
    bot.cfg = {
        "mode": "paper",
        "watchlist": ["AAPL", "MSFT"],
        "risk": {"max_risk_per_trade_pct": 2, "max_position_pct": 15, "trailing_stop_pct": 0},
        "timing": {"max_data_age_seconds": 120},
        "execution": {
            "entry_limit_buffer_pct": 0.1,
            "allow_fractional_shares": allow_fractional,
            "fractional_qty_decimals": 4,
            "min_order_notional_usd": 1.0,
            "fractional_hold_mode": "intraday",
            "fractional_force_close_time_et": "15:50",
            "fractional_monitor_seconds": 12,
        },
    }
    bot.store = Store(tmp_path / "bot.db")
    bot.session_id = "test1234"
    bot.high_water_mark = 100.0
    bot.broker = MagicMock()
    bot.ws = MagicMock()
    bot.notify = MagicMock()
    return bot


# --- helpers ---


def test_floor_qty_never_rounds_up() -> None:
    assert floor_qty(0.12349, 4) == 0.1234
    assert floor_qty(0.99999, 4) == 0.9999
    assert floor_qty(0.5, 4) == 0.5
    assert floor_qty(0.0, 4) == 0.0
    assert floor_qty(-0.1, 4) == 0.0


def test_is_fractional_and_sub_one_qty() -> None:
    assert is_fractional_qty(0.5) is True
    assert is_fractional_qty(1.6) is True
    assert is_fractional_qty(1.0) is False
    assert is_fractional_qty(0.0) is False

    assert is_sub_one_qty(0.5) is True
    assert is_sub_one_qty(0.9999) is True
    assert is_sub_one_qty(1.0) is False
    assert is_sub_one_qty(1.6) is False
    assert is_sub_one_qty(0.0) is False


def test_stop_client_order_id_deterministic_and_short() -> None:
    c1 = stop_client_order_id("paper", "paper-c1-AAPL-buy-abcd1234", "AAPL", 1)
    c2 = stop_client_order_id("paper", "paper-c1-AAPL-buy-abcd1234", "AAPL", 1)
    c3 = stop_client_order_id("paper", "paper-c1-AAPL-buy-abcd1234", "AAPL", 2)
    assert c1 == c2
    assert c1 != c3
    assert len(c1) <= 48


def test_is_past_force_close_normal_and_early() -> None:
    assert is_past_force_close(datetime(2026, 12, 28, 15, 49, tzinfo=ET), "15:50", "16:00") is False
    assert is_past_force_close(datetime(2026, 12, 28, 15, 50, tzinfo=ET), "15:50", "16:00") is True
    # Early close at 13:00 -> force-close at 12:50 ET
    assert is_past_force_close(datetime(2026, 11, 27, 12, 49, tzinfo=ET), "15:50", "13:00") is False
    assert is_past_force_close(datetime(2026, 11, 27, 12, 50, tzinfo=ET), "15:50", "13:00") is True


def test_fmt_qty_preserves_fractional_decimals() -> None:
    assert _fmt_qty(10.0) == "10"
    assert _fmt_qty(0.5) == "0.5"
    assert _fmt_qty(0.1234) == "0.1234"
    assert _fmt_qty(0.1200) == "0.12"


# --- config ---


def test_execution_config_defaults_and_rejects_overnight() -> None:
    cfg = ExecutionConfig(entry_limit_buffer_pct=0.1)
    assert cfg.allow_fractional_shares is True
    assert cfg.fractional_qty_decimals == 4
    assert cfg.min_order_notional_usd == 1.0
    assert cfg.fractional_hold_mode == "intraday"

    with pytest.raises(ValueError):
        ExecutionConfig(entry_limit_buffer_pct=0.1, fractional_hold_mode="overnight")


# --- sizing ---


def test_sizing_above_one_always_floors_to_whole_integer() -> None:
    # equity=1000, max_position_pct=16 -> $160 / $100 = 1.6 raw shares -> must become 1.0
    ok, shares, entry, stop, target, reasons = size_position(
        Proposal(action="BUY", ticker="AAPL", stop_loss_pct=5, take_profit_pct=10),
        equity=1000.0,
        atr=2.0,
        entry_price=100.0,
        max_risk_per_trade_pct=20,
        max_position_pct=16,
        scale_by_confidence=False,
        allow_fractional_shares=True,
    )
    assert ok is True
    assert shares == 1.0


def test_sizing_sub_one_rejected_when_fractional_disabled() -> None:
    ok, shares, *_ , reasons = size_position(
        Proposal(action="BUY", ticker="AAPL", stop_loss_pct=5, take_profit_pct=10),
        equity=500.0,
        atr=2.0,
        entry_price=200.0,
        max_risk_per_trade_pct=2,
        max_position_pct=15,
        scale_by_confidence=False,
        allow_fractional_shares=False,
    )
    assert ok is False
    assert reasons and "allow_fractional_shares" in reasons[-1]


def test_sizing_sub_one_floors_down_when_fractional_enabled() -> None:
    # equity=500, max_position_pct=15 -> $75 / $200 = 0.375; risk=2%=$10 / $10 = 1.0 -> min=0.375
    ok, shares, entry, stop, target, reasons = size_position(
        Proposal(action="BUY", ticker="AAPL", stop_loss_pct=5, take_profit_pct=10),
        equity=500.0,
        atr=2.0,
        entry_price=200.0,
        max_risk_per_trade_pct=2,
        max_position_pct=15,
        scale_by_confidence=False,
        allow_fractional_shares=True,
        fractional_qty_decimals=4,
        min_order_notional_usd=1.0,
    )
    assert ok is True
    assert shares == 0.375


def test_sizing_skips_below_min_notional() -> None:
    # equity=50, max_risk=1%=$0.50 / $5 stop = 0.1 share * $100 = $10; use smaller equity=$4
    ok, shares, *_, reasons = size_position(
        Proposal(action="BUY", ticker="AAPL", stop_loss_pct=5, take_profit_pct=10),
        equity=4.0,
        atr=2.0,
        entry_price=100.0,
        max_risk_per_trade_pct=1,
        max_position_pct=15,
        scale_by_confidence=False,
        allow_fractional_shares=True,
        min_order_notional_usd=1.0,
    )
    assert ok is False
    assert reasons and "min_order_notional_usd" in reasons[-1]


# --- broker ---


def test_broker_is_fractionable_caches_and_fails_closed() -> None:
    b = Broker("k", "s", paper=True)
    b._trading = MagicMock()
    b._trading.get_asset.return_value = SimpleNamespace(fractionable=True)
    assert b.is_fractionable("AAPL") is True
    assert b.is_fractionable("AAPL") is True
    assert b._trading.get_asset.call_count == 1

    from alpaca.common.exceptions import APIError

    b._trading.get_asset.side_effect = APIError("boom")
    assert b.is_fractionable("BAD") is False


def test_broker_submit_limit_rejects_gtc_for_fractional() -> None:
    b = Broker("k", "s", paper=True)
    b._trading = MagicMock()
    with pytest.raises(ValueError, match="TimeInForce.DAY"):
        b.submit_limit_order("AAPL", 0.5, OrderSide.BUY, 150.0, "coid-1", time_in_force=TimeInForce.GTC)


def test_broker_submit_stop_forces_day_for_fractional() -> None:
    b = Broker("k", "s", paper=True)
    b._trading = MagicMock()
    b._trading.submit_order.return_value = SimpleNamespace(client_order_id="coid-s1")
    b.submit_stop_order("AAPL", 0.5, 140.0, "coid-s1", time_in_force=TimeInForce.GTC)
    submitted_req = b._trading.submit_order.call_args[0][0]
    assert submitted_req.time_in_force == TimeInForce.DAY


# --- partial-fill stop growth ---


def test_ensure_fractional_stop_submits_then_replaces_on_partial_fill() -> None:
    broker = MagicMock()
    broker.get_open_stop_orders.return_value = []
    res1 = ensure_fractional_stop(
        broker, "paper", "AAPL", "paper-c1-AAPL-buy-x", filled_qty=0.2, stop_price=190.0, prev_fill_seq=0
    )
    assert res1.ok is True
    assert res1.action == "submitted"
    assert res1.fill_seq == 1
    assert broker.submit_stop_order.call_args.kwargs["qty"] == 0.2
    assert broker.submit_stop_order.call_args.kwargs["time_in_force"] == TimeInForce.DAY

    # Partial fill grows from 0.2 -> 0.5: atomic replace
    broker.get_open_stop_orders.return_value = [{"id": "s1", "qty": 0.2, "filled_qty": 0.0}]
    res2 = ensure_fractional_stop(
        broker, "paper", "AAPL", "paper-c1-AAPL-buy-x", filled_qty=0.5, stop_price=190.0, prev_fill_seq=res1.fill_seq
    )
    assert res2.ok is True
    assert res2.action == "replaced"
    assert res2.fill_seq == 2
    assert broker.replace_stop_order.call_args.kwargs["new_qty"] == 0.5


def test_ensure_fractional_stop_falls_back_to_cancel_resubmit() -> None:
    broker = MagicMock()
    broker.get_open_stop_orders.side_effect = [
        [{"id": "s1", "qty": 0.2, "filled_qty": 0.0}],
        [],  # cleared after cancel
    ]
    broker.replace_stop_order.side_effect = RuntimeError("qty replace unsupported")
    res = ensure_fractional_stop(
        broker, "paper", "AAPL", "paper-c1-AAPL-buy-x", filled_qty=0.5, stop_price=190.0, prev_fill_seq=1
    )
    assert res.ok is True
    assert res.action == "canceled_resubmitted"
    assert res.fill_seq == 2
    broker.cancel_order.assert_called_once_with("s1")
    assert broker.submit_stop_order.call_args.kwargs["qty"] == 0.5
    assert broker.submit_stop_order.call_args.kwargs["time_in_force"] == TimeInForce.DAY


# --- main bot integration ---


def test_execute_buy_routes_fractional_and_blocks_non_fractionable(tmp_path: Path) -> None:
    bot = _make_bot(tmp_path, allow_fractional=True)
    decision = Decision(approved=True, shares=0.25, entry=200.0, stop=190.0, target=220.0)

    bot.broker.is_fractionable.return_value = False
    assert bot._execute_buy(1, "AAPL", decision) is False
    bot.broker.submit_limit_order.assert_not_called()
    bot.broker.submit_bracket_order.assert_not_called()

    bot.broker.is_fractionable.return_value = True
    bot.broker.submit_limit_order.return_value = SimpleNamespace(client_order_id="paper-c1-AAPL-buy-test1234")
    assert bot._execute_buy(1, "AAPL", decision) is True
    bot.broker.submit_limit_order.assert_called_once()
    assert bot.broker.submit_limit_order.call_args.kwargs["time_in_force"] == TimeInForce.DAY
    bot.broker.submit_bracket_order.assert_not_called()

    # Whole share >= 1 uses bracket GTC as before
    whole_decision = Decision(approved=True, shares=2.0, entry=200.0, stop=190.0, target=220.0)
    bot.broker.submit_bracket_order.return_value = SimpleNamespace(client_order_id="paper-c2-MSFT-buy-test1234")
    assert bot._execute_buy(2, "MSFT", whole_decision) is True
    bot.broker.submit_bracket_order.assert_called_once()
    assert bot.broker.submit_bracket_order.call_args.kwargs["time_in_force"] == TimeInForce.GTC


def test_sync_orders_handles_fractional_partial_then_full_fill(tmp_path: Path) -> None:
    bot = _make_bot(tmp_path, allow_fractional=True)
    cycle_id = bot.store.insert_cycle("paper", "hash", True, False, False)
    buy_coid = "paper-c1-AAPL-buy-test1234"
    bot.store.insert_order(
        cycle_id=cycle_id,
        ticker="AAPL",
        side="BUY",
        order_type="limit",
        qty=0.5,
        limit_price=200.0,
        stop_price=190.0,
        take_profit_price=220.0,
        client_order_id=buy_coid,
        status="submitted",
    )

    # First poll: partially filled 0.2 -> submit DAY stop for 0.2
    bot.broker.get_order_by_client_id.return_value = SimpleNamespace(
        status="partially_filled", filled_qty=0.2, filled_avg_price=200.0, filled_at=None
    )
    bot.broker.get_open_stop_orders.return_value = []
    bot._sync_orders()
    assert bot.broker.submit_stop_order.call_args.kwargs["qty"] == 0.2
    assert bot.broker.submit_stop_order.call_args.kwargs["time_in_force"] == TimeInForce.DAY

    # Second poll: fully filled 0.5 -> replace stop to 0.5 and record stop_live_at
    def _lookup(coid: str):
        if coid == buy_coid:
            return SimpleNamespace(
                status="filled",
                filled_qty=0.5,
                filled_avg_price=200.0,
                filled_at="2026-12-28T15:00:00+00:00",
            )
        return SimpleNamespace(status="replaced", filled_qty=0.0, filled_avg_price=None, filled_at=None)

    bot.broker.get_order_by_client_id.side_effect = _lookup
    bot.broker.get_open_stop_orders.return_value = [{"id": "s1", "qty": 0.2, "filled_qty": 0.0}]
    bot._sync_orders()
    assert bot.broker.replace_stop_order.call_args.kwargs["new_qty"] == 0.5

    row = bot.store.fetch_all("SELECT * FROM orders WHERE client_order_id=?", (buy_coid,))[0]
    assert row["status"] == "filled"
    assert row["stop_live_at"] is not None


def test_sync_orders_sell_fill_clears_known_position(tmp_path: Path) -> None:
    bot = _make_bot(tmp_path, allow_fractional=True)
    cycle_id = bot.store.insert_cycle("paper", "hash", True, False, False)
    stop_coid = "paper-fsl-AAPL-12345678-f1"
    bot._save_known_positions({"AAPL": 0.5})
    bot.store.insert_order(
        cycle_id=cycle_id,
        ticker="AAPL",
        side="SELL",
        order_type="stop",
        qty=0.5,
        limit_price=None,
        stop_price=190.0,
        take_profit_price=None,
        client_order_id=stop_coid,
        status="submitted",
    )
    bot.broker.get_order_by_client_id.return_value = SimpleNamespace(
        status="filled", filled_qty=0.5, filled_avg_price=190.0, filled_at="2026-12-28T16:00:00+00:00"
    )
    bot._sync_orders()
    assert bot._load_known_positions() == {}


def test_fractional_monitor_skips_stale_tp_and_closes_on_fresh_hit(tmp_path: Path) -> None:
    bot = _make_bot(tmp_path, allow_fractional=True)
    cycle_id = bot.store.insert_cycle("paper", "hash", True, False, False)
    bot.store.insert_order(
        cycle_id=cycle_id,
        ticker="AAPL",
        side="BUY",
        order_type="limit",
        qty=0.5,
        limit_price=200.0,
        stop_price=190.0,
        take_profit_price=220.0,
        client_order_id="paper-c1-AAPL-buy-tp",
        status="filled",
    )
    bot._save_known_positions({"AAPL": 0.5})
    bot.broker.get_clock.return_value = SimpleNamespace(is_open=True)
    bot.broker.get_market_calendar.return_value = SimpleNamespace(error=None, close_time="16:00")

    # Stale quote should NOT trigger close
    bot.ws.get_quote.return_value = {"bid_price": 225.0}
    bot.ws.quote_age_seconds.return_value = 999.0
    bot._run_fractional_monitor()
    bot.broker.close_position.assert_not_called()

    # Fresh quote >= target triggers close_position (only if before force-close time)
    bot.ws.quote_age_seconds.return_value = 1.0
    bot.cfg["execution"]["fractional_force_close_time_et"] = "23:59"
    bot._run_fractional_monitor()
    bot.broker.close_position.assert_called_once_with("AAPL")
    assert bot._load_known_positions() == {}


def test_fractional_monitor_force_closes_at_eod_and_alerts_on_failure(tmp_path: Path) -> None:
    bot = _make_bot(tmp_path, allow_fractional=True)
    bot._save_known_positions({"AAPL": 0.5})
    bot.broker.get_clock.return_value = SimpleNamespace(is_open=True)
    bot.broker.get_market_calendar.return_value = SimpleNamespace(error=None, close_time="16:00")
    bot.cfg["execution"]["fractional_force_close_time_et"] = "00:00"
    bot.broker.close_position.side_effect = RuntimeError("broker down")

    bot._run_fractional_monitor()
    bot.broker.close_position.assert_called_once_with("AAPL")
    alerts = bot.store.fetch_all("SELECT kind FROM alerts")
    assert any(a["kind"] == "Fractional EOD Close Failed" for a in alerts)
