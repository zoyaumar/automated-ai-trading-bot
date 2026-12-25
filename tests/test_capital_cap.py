"""Tests for optional max_capital_usd capital cap."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from bot.capital import apply_capital_cap, capped_equity, compute_exposure
from bot.config import BotConfig
from bot.main import TradingBot
from bot.risk import AccountSnapshot, MarketSnapshot, Proposal, check_drawdown, validate
from bot.store import Store


def _make_bot(tmp_path: Path, max_capital_usd: float | None = 300.0) -> TradingBot:
    bot = TradingBot.__new__(TradingBot)
    bot.cfg = {
        "mode": "paper",
        "max_capital_usd": max_capital_usd,
        "watchlist": ["AAPL", "MSFT"],
        "risk": {
            "max_risk_per_trade_pct": 2,
            "max_position_pct": 15,
            "max_open_positions": 5,
            "max_total_open_risk_pct": 25,
            "min_cash_pct": 15,
            "daily_loss_limit_pct": 5,
            "max_drawdown_pct": 15,
            "min_stop_atr_multiple": 1.5,
            "max_stop_pct": 8,
            "min_reward_to_risk": 1.5,
            "scale_by_confidence": False,
        },
        "timing": {
            "skip_first_minutes": 15,
            "skip_last_minutes": 30,
            "max_data_age_seconds": 120,
            "earnings_skip_trading_days": 1,
        },
        "news": {"earnings_filter_enabled": False},
        "execution": {
            "entry_limit_buffer_pct": 0.1,
            "allow_fractional_shares": True,
            "fractional_qty_decimals": 4,
            "min_order_notional_usd": 1.0,
        },
    }
    bot.store = Store(tmp_path / "bot.db")
    bot.paused = False
    bot.drawdown_suspended = False
    bot.high_water_mark = 0.0
    bot.daily_start_equity = 0.0
    bot._last_real_equity = None
    bot._last_real_cash = None
    bot.broker = MagicMock()
    bot.notify = MagicMock()
    return bot


def _acct(
    equity: float,
    cash: float | None = None,
    buying_power: float | None = None,
    positions: dict | None = None,
    open_orders: list | None = None,
    last_equity: float | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        equity=equity,
        cash=equity if cash is None else cash,
        buying_power=equity if buying_power is None else buying_power,
        positions=positions or {},
        open_orders=open_orders or [],
        daily_start_equity=equity if last_equity is None else last_equity,
        high_water_mark=equity,
    )


def test_capped_equity_excludes_profits_tracks_losses_and_clamps_real() -> None:
    # Start flat: $300 of $1,000
    assert capped_equity(1000.0, 300.0, 1000.0) == 300.0
    # Profit +$30 stays outside the cap
    assert capped_equity(1030.0, 300.0, 1000.0) == 300.0
    # Loss -$30 reduces capped equity to $270
    assert capped_equity(970.0, 300.0, 1000.0) == 270.0
    # Real account starts below cap: clamped to real equity
    assert capped_equity(200.0, 300.0, 200.0) == 200.0
    # Real account drops by $800 from $1,000 baseline: $300 slice is wiped out -> 0
    assert capped_equity(200.0, 300.0, 1000.0) == 0.0
    # Severe loss below 0 clamps to 0
    assert capped_equity(600.0, 300.0, 1000.0) == 0.0


def test_apply_capital_cap_cash_and_bp_avoid_double_counting_pending() -> None:
    res = apply_capital_cap(
        real_equity=1000.0,
        real_cash=900.0,
        real_buying_power=850.0,
        positions={"AAPL": {"market_value": 100.0}},
        open_orders=[{"side": "buy", "qty": 0.25, "filled_qty": 0.0, "limit_price": 200.0}],
        cap_usd=300.0,
        baseline_equity=1000.0,
        daily_start_equity=300.0,
        high_water_mark=300.0,
    )
    assert res["equity"] == 300.0
    # cash excludes held ($100) only; risk.check_cash_floor subtracts pending ($50)
    assert res["cash"] == 200.0
    # buying_power mirrors Alpaca by subtracting both held ($100) and pending ($50)
    assert res["buying_power"] == 150.0


def test_account_snapshot_never_uses_portfolio_history_when_capped(tmp_path: Path) -> None:
    bot = _make_bot(tmp_path, max_capital_usd=300.0)
    bot.broker.get_account.return_value = _acct(1000.0)
    bot.broker.get_account_flat.return_value = _acct(1000.0)

    snap = bot._account_snapshot()
    bot.broker.get_peak_equity_from_history.assert_not_called()
    assert snap.equity == 300.0
    assert snap.cash == 300.0
    assert snap.buying_power == 300.0
    assert snap.daily_start_equity == 300.0
    assert snap.high_water_mark == 300.0


def test_sizing_and_drawdown_scale_to_capital_cap(tmp_path: Path) -> None:
    bot = _make_bot(tmp_path, max_capital_usd=300.0)
    bot.broker.get_account.return_value = _acct(1000.0)
    bot.broker.get_account_flat.return_value = _acct(1000.0)
    snap = bot._account_snapshot()

    # max_position_pct=15% of $300 = $45 -> @ $200 = 0.225 shares (not 15% of $1000 = $150)
    market = MarketSnapshot(
        price=200.0, atr=3.0, quote_age_seconds=1.0, websocket_healthy=True,
        earnings_within_days=None, market_open=True, minutes_since_open=60, minutes_to_close=120,
    )
    decision = validate(
        Proposal(action="BUY", ticker="AAPL", confidence=0.8, stop_loss_pct=5.0, take_profit_pct=10.0),
        snap, market, bot.cfg,
    )
    assert decision.approved is True
    assert decision.shares == 0.225

    # Loss of $45 on the $1,000 account -> capped equity=$255 -> 15% drawdown hits limit!
    bot.broker.get_account.return_value = _acct(955.0)
    bot.broker.get_account_flat.return_value = _acct(955.0)
    loss_snap = bot._account_snapshot()
    assert loss_snap.equity == 255.0
    ok, reasons = check_drawdown(loss_snap, daily_loss_limit_pct=5.0, max_drawdown_pct=15.0)
    assert ok is False
    assert reasons is not None


def test_lowered_cap_rebaselines_and_pauses_when_exposure_exceeds_cap(tmp_path: Path) -> None:
    bot = _make_bot(tmp_path, max_capital_usd=300.0)
    bot.broker.get_account.return_value = _acct(1000.0)
    bot.broker.get_account_flat.return_value = _acct(1000.0)
    bot._account_snapshot()
    assert bot.paused is False

    # User lowers cap to $100 while holding $200 position
    bot.cfg["max_capital_usd"] = 100.0
    bot.broker.get_account.return_value = _acct(
        1000.0, cash=800.0, buying_power=800.0, positions={"AAPL": {"market_value": 200.0}}
    )
    bot.broker.get_account_flat.return_value = _acct(
        1000.0, cash=800.0, buying_power=800.0, positions={"AAPL": {"market_value": 200.0}}
    )
    snap = bot._account_snapshot()
    assert snap.equity == 100.0
    assert snap.cash == 0.0
    assert snap.buying_power == 0.0
    assert bot.paused is True
    alerts = {a["kind"] for a in bot.store.fetch_all("SELECT kind FROM alerts")}
    assert "Capital Cap Updated" in alerts
    assert "Capital Cap Exceeded" in alerts


def test_removing_cap_clears_state_and_uses_full_account(tmp_path: Path) -> None:
    bot = _make_bot(tmp_path, max_capital_usd=300.0)
    bot.broker.get_account.return_value = _acct(1000.0)
    bot.broker.get_account_flat.return_value = _acct(1000.0)
    bot._account_snapshot()
    assert bot.store.get_state("capital_cap_usd") == "300.0"

    bot.cfg["max_capital_usd"] = None
    bot.broker.get_peak_equity_from_history.return_value = 1050.0
    snap = bot._account_snapshot()
    assert snap.equity == 1000.0
    assert snap.high_water_mark == 1050.0
    assert bot.store.get_state("capital_cap_usd") == ""


def test_config_rejects_non_positive_max_capital_usd() -> None:
    with pytest.raises(ValueError):
        BotConfig(
            mode="paper",
            cycle_minutes=30,
            safety_check_minutes=5,
            max_capital_usd=0,
            watchlist=["AAPL"],
            risk={
                "max_risk_per_trade_pct": 2,
                "max_position_pct": 15,
                "max_open_positions": 5,
                "max_total_open_risk_pct": 25,
                "min_cash_pct": 15,
                "daily_loss_limit_pct": 5,
                "max_drawdown_pct": 15,
                "min_stop_atr_multiple": 1.5,
                "max_stop_pct": 8,
                "min_reward_to_risk": 1.5,
            },
            timing={
                "skip_first_minutes": 15,
                "skip_last_minutes": 30,
                "max_data_age_seconds": 120,
                "cancel_unfilled_entry_minutes": 10,
            },
            news={"headlines_enabled": True, "earnings_filter_enabled": True},
            llm={"providers": [{"name": "t", "provider": "openai_compat", "base_url": "http://x", "model": "m", "api_key_env": "K"}]},
            execution={"entry_limit_buffer_pct": 0.1},
            monitoring={"heartbeat_minutes": 5, "alert_after_minutes": 15},
        )
