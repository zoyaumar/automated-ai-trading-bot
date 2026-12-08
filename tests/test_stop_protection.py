"""Thorough tests for missing-stop race conditions across Broker and TradingBot."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from alpaca.trading.enums import OrderSide, OrderStatus

import bot.broker as broker_mod
from bot.broker import Broker, BrokerAccount, BrokerClock, MarketCalendar
from bot.llm.base import LLMResult
from bot.main import TradingBot


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TradingBot:
    import yaml

    cfg = {
        "mode": "paper",
        "cycle_minutes": 30,
        "safety_check_minutes": 5,
        "watchlist": ["AAPL", "MSFT"],
        "risk": {
            "max_risk_per_trade_pct": 2, "max_position_pct": 15,
            "max_open_positions": 5, "max_total_open_risk_pct": 4,
            "min_cash_pct": 15, "daily_loss_limit_pct": 5,
            "max_drawdown_pct": 15, "min_stop_atr_multiple": 1.5,
            "max_stop_pct": 8, "min_reward_to_risk": 1.5,
        },
        "timing": {
            "skip_first_minutes": 15, "skip_last_minutes": 30,
            "max_data_age_seconds": 120, "cancel_unfilled_entry_minutes": 10,
            "earnings_skip_trading_days": 1,
        },
        "news": {"headlines_enabled": False, "earnings_filter_enabled": False},
        "llm": {
            "providers": [
                {
                    "name": "primary", "provider": "openai_compat",
                    "base_url": "https://primary.example/v1", "model": "m1",
                    "api_key_env": "TEST_PRIMARY_KEY",
                },
            ],
            "timeout_seconds": 10,
            "max_calls_per_day": 50,
            "monthly_budget_usd": 0,
            "input_cost_per_mtok": 0,
            "output_cost_per_mtok": 0,
        },
        "execution": {"entry_limit_buffer_pct": 0.1},
        "monitoring": {"heartbeat_minutes": 5, "alert_after_minutes": 15},
    }
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.dump(cfg), encoding="utf-8")

    monkeypatch.setenv("ALPACA_PAPER_KEY", "pk_test")
    monkeypatch.setenv("ALPACA_PAPER_SECRET", "sk_test")
    monkeypatch.setenv("TEST_PRIMARY_KEY", "k1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "999")
    monkeypatch.setenv("HEARTBEAT_URL", "")
    monkeypatch.chdir(tmp_path)

    bot = TradingBot(str(cfg_path))
    bot.notify.send_message = MagicMock(return_value=True)
    bot.notify.send_alert = MagicMock(return_value=True)
    bot.notify.send_order_filled = MagicMock(return_value=True)
    bot.notify.send_daily_summary = MagicMock(return_value=True)
    return bot


def _alpaca_order(
    symbol: str,
    side: OrderSide | str,
    qty: str | float,
    *,
    stop_price: str | float | None = None,
    limit_price: str | float | None = None,
    filled_qty: str | float = "0",
    status: OrderStatus | str = OrderStatus.NEW,
    order_id: str = "ord-1",
    client_order_id: str = "coid-1",
    order_type: str = "stop",
    order_class: str = "bracket",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=order_id,
        client_order_id=client_order_id,
        symbol=symbol,
        side=side,
        order_type=order_type,
        order_class=order_class,
        time_in_force="gtc",
        status=status,
        qty=str(qty),
        filled_qty=str(filled_qty),
        filled_avg_price=None,
        limit_price=str(limit_price) if limit_price is not None else None,
        stop_price=str(stop_price) if stop_price is not None else None,
        created_at=None,
        submitted_at=None,
        filled_at=None,
        legs=[],
    )


def _alpaca_position(symbol: str, qty: float, avg: float = 150.0) -> SimpleNamespace:
    return SimpleNamespace(
        symbol=symbol,
        qty=str(qty),
        avg_entry_price=str(avg),
        market_value=str(qty * avg),
        unrealized_pl="0.0",
    )


def _alpaca_account(equity: float = 100_000.0) -> SimpleNamespace:
    return SimpleNamespace(
        equity=str(equity),
        cash=str(equity),
        buying_power=str(equity),
        last_equity=str(equity),
    )


# ---------------------------------------------------------------------------
# Broker.get_existing_stop_quantities & Broker.reconcile unit tests
# ---------------------------------------------------------------------------

def test_broker_get_existing_stop_quantities_counts_bracket_and_standalone_stops() -> None:
    broker = Broker("k", "s", paper=True)
    broker._trading = MagicMock()
    broker._trading.get_orders.return_value = [
        # Parent bracket BUY (should be ignored)
        _alpaca_order("AAPL", OrderSide.BUY, 10, limit_price=150.0, status=OrderStatus.NEW, order_id="p1"),
        # Bracket TP limit leg (sell, no stop_price -> ignored)
        _alpaca_order("AAPL", OrderSide.SELL, 10, limit_price=170.0, status=OrderStatus.HELD, order_id="tp1"),
        # Bracket SL stop leg (held -> counted!)
        _alpaca_order("AAPL", OrderSide.SELL, 10, stop_price=140.0, status=OrderStatus.HELD, order_id="sl1"),
        # Active standalone stop on MSFT
        _alpaca_order("MSFT", OrderSide.SELL, 5, stop_price=280.0, status=OrderStatus.NEW, order_id="sl2"),
    ]

    stops = broker.get_existing_stop_quantities()
    assert stops == {"AAPL": 10.0, "MSFT": 5.0}
    req = broker._trading.get_orders.call_args[0][0]
    assert req.nested is False


def test_broker_get_existing_stop_quantities_partial_fills_and_dead_orders() -> None:
    broker = Broker("k", "s", paper=True)
    broker._trading = MagicMock()
    broker._trading.get_orders.return_value = [
        # Partially filled stop: 10 qty, 4 filled -> 6 remaining open stop qty
        _alpaca_order(
            "AAPL", OrderSide.SELL, 10, filled_qty=4, stop_price=140.0,
            status=OrderStatus.PARTIALLY_FILLED, order_id="s1",
        ),
        # Dead/filled statuses should be excluded defensively
        _alpaca_order("AAPL", OrderSide.SELL, 10, stop_price=140.0, status=OrderStatus.CANCELED, order_id="s2"),
        _alpaca_order("MSFT", OrderSide.SELL, 5, stop_price=280.0, status=OrderStatus.FILLED, order_id="s3"),
        _alpaca_order("NVDA", OrderSide.SELL, 3, stop_price=100.0, status=OrderStatus.EXPIRED, order_id="s4"),
    ]

    stops = broker.get_existing_stop_quantities()
    assert stops == {"AAPL": 6.0}


def test_broker_reconcile_survives_transient_bracket_activation_lag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broker_mod, "UNPROTECTED_RECHECK_DELAY", 0.0)
    broker = Broker("k", "s", paper=True)
    broker._trading = MagicMock()
    broker._trading.get_account.return_value = _alpaca_account()
    broker._trading.get_all_positions.return_value = [_alpaca_position("AAPL", 10)]

    sl_leg = _alpaca_order("AAPL", OrderSide.SELL, 10, stop_price=140.0, status=OrderStatus.NEW, order_id="sl1")

    # Call sequence of get_orders:
    # pass 1: nested=True ([]), nested=False ([]) -> looks unprotected
    # pass 2 (retry 1): nested=True ([]), nested=False ([]) -> still activating
    # pass 3 (retry 2): nested=True ([sl_leg]), nested=False ([sl_leg]) -> leg now active!
    broker._trading.get_orders.side_effect = [
        [], [],
        [], [],
        [sl_leg], [sl_leg],
    ]

    rec = broker.reconcile()
    assert rec["positions"] == {"AAPL": 10.0}
    assert rec["unprotected_positions"] == []


def test_broker_reconcile_clears_when_position_closes_mid_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broker_mod, "UNPROTECTED_RECHECK_DELAY", 0.0)
    broker = Broker("k", "s", paper=True)
    broker._trading = MagicMock()
    broker._trading.get_account.return_value = _alpaca_account()
    # First get_all_positions sees AAPL=10 (just before close); retry sees empty positions
    broker._trading.get_all_positions.side_effect = [
        [_alpaca_position("AAPL", 10)],
        [],
    ]
    broker._trading.get_orders.side_effect = [
        [], [],  # pass 1: orders already closed
        [], [],  # pass 2: position also cleared
    ]

    rec = broker.reconcile()
    assert rec["positions"] == {}
    assert rec["unprotected_positions"] == []


def test_broker_reconcile_reports_under_covered_position(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broker_mod, "UNPROTECTED_RECHECK_DELAY", 0.0)
    broker = Broker("k", "s", paper=True)
    broker._trading = MagicMock()
    broker._trading.get_account.return_value = _alpaca_account()
    broker._trading.get_all_positions.return_value = [_alpaca_position("AAPL", 10)]
    partial_stop = _alpaca_order("AAPL", OrderSide.SELL, 6, stop_price=140.0, status=OrderStatus.NEW)
    broker._trading.get_orders.return_value = [partial_stop]

    rec = broker.reconcile()
    assert rec["unprotected_positions"] == ["AAPL"]


# ---------------------------------------------------------------------------
# TradingBot._protection_check / _recover_unprotected_positions race tests
# ---------------------------------------------------------------------------

def test_protection_check_skips_recovery_without_false_alert_when_bracket_stop_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    cid = bot.store.insert_cycle("paper", bot.settings.config_hash, True, False, False)
    bot.store.insert_order(cid, "MSFT", "BUY", "limit", 5, 300.0, 285.0, 330.0, "coid-2", "filled")
    bot._save_known_positions({"MSFT": 5.0})

    bot.broker.reconcile = MagicMock(side_effect=[
        {"positions": {"MSFT": 5.0}, "open_orders": [], "unprotected_positions": ["MSFT"]},
        {"positions": {"MSFT": 5.0}, "open_orders": [], "unprotected_positions": []},
    ])
    bot.broker.get_existing_stop_quantities = MagicMock(return_value={"MSFT": 5.0})
    bot.broker.submit_stop_order = MagicMock()
    bot.broker.close_position = MagicMock()

    assert bot._protection_check() is True
    bot.broker.submit_stop_order.assert_not_called()
    bot.broker.close_position.assert_not_called()
    bot.notify.send_alert.assert_not_called()
    bot.store.close()


def test_protection_check_does_not_close_or_pause_when_reconcile_keeps_lagging_but_stops_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduces the bug where 'already_protected' in recovered triggered emergency close."""
    bot = _make_bot(tmp_path, monkeypatch)
    cid = bot.store.insert_cycle("paper", bot.settings.config_hash, True, False, False)
    bot.store.insert_order(cid, "MSFT", "BUY", "limit", 5, 300.0, 285.0, 330.0, "coid-2", "filled")
    bot._save_known_positions({"MSFT": 5.0})

    # Both initial and final reconcile report MSFT unprotected, while flat stop query sees 5.0
    bot.broker.reconcile = MagicMock(return_value={
        "positions": {"MSFT": 5.0}, "open_orders": [], "unprotected_positions": ["MSFT"],
    })
    bot.broker.get_existing_stop_quantities = MagicMock(return_value={"MSFT": 5.0})
    bot.broker.submit_stop_order = MagicMock()
    bot.broker.close_position = MagicMock()

    assert bot._protection_check() is True
    bot.broker.submit_stop_order.assert_not_called()
    bot.broker.close_position.assert_not_called()
    bot.notify.send_alert.assert_not_called()
    bot.store.close()


def test_protection_check_fails_closed_if_bracket_stop_disappears_before_final_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    bot._save_known_positions({"MSFT": 5.0})

    bot.broker.reconcile = MagicMock(return_value={
        "positions": {"MSFT": 5.0}, "open_orders": [], "unprotected_positions": ["MSFT"],
    })
    # Initial check sees stop=5.0, final verification sees stop=0.0 (cancelled!)
    bot.broker.get_existing_stop_quantities = MagicMock(side_effect=[{"MSFT": 5.0}, {}])
    bot.broker.submit_stop_order = MagicMock()
    bot.broker.close_position = MagicMock()

    assert bot._protection_check() is False
    bot.notify.send_alert.assert_called_once()
    assert bot.notify.send_alert.call_args[0][0] == "Missing Stop"
    bot.store.close()


def test_protection_check_fails_closed_if_position_grows_above_existing_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    bot._save_known_positions({"MSFT": 10.0})

    bot.broker.reconcile = MagicMock(side_effect=[
        {"positions": {"MSFT": 5.0}, "open_orders": [], "unprotected_positions": ["MSFT"]},
        {"positions": {"MSFT": 10.0}, "open_orders": [], "unprotected_positions": ["MSFT"]},
    ])
    bot.broker.get_existing_stop_quantities = MagicMock(side_effect=[{"MSFT": 5.0}, {"MSFT": 5.0}])

    assert bot._protection_check() is False
    assert bot.notify.send_alert.call_args[0][0] == "Missing Stop"
    bot.store.close()


def test_race_submit_stop_fails_because_bracket_leg_activated_just_in_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test race: initial check misses bracket leg, but pre-submit re-check finds it.
    
    With the fix, we re-check get_existing_stop_quantities right before submitting.
    If the bracket leg is now visible, we skip the submit entirely.
    """
    bot = _make_bot(tmp_path, monkeypatch)
    cid = bot.store.insert_cycle("paper", bot.settings.config_hash, True, False, False)
    bot.store.insert_order(cid, "AAPL", "BUY", "limit", 10, 150.0, 140.0, 170.0, "coid-1", "filled")
    bot._save_known_positions({"AAPL": 10.0})

    bot.broker.reconcile = MagicMock(side_effect=[
        {"positions": {"AAPL": 10.0}, "open_orders": [], "unprotected_positions": ["AAPL"]},
        {"positions": {"AAPL": 10.0}, "open_orders": [], "unprotected_positions": []},
    ])
    # Initial check misses activating leg; pre-submit re-check sees leg is live!
    # Call sequence: 1) initial check in _recover_unprotected_positions
    #                2) pre-submit re-check (finds leg)
    bot.broker.get_existing_stop_quantities = MagicMock(side_effect=[{}, {"AAPL": 10.0}])
    bot.broker.submit_stop_order = MagicMock(side_effect=RuntimeError("insufficient qty available for order"))
    bot.broker.close_position = MagicMock()

    assert bot._protection_check() is True
    # With the fix, submit_stop_order is NOT called because pre-submit check finds the leg
    bot.broker.submit_stop_order.assert_not_called()
    bot.broker.close_position.assert_not_called()
    bot.notify.send_alert.assert_not_called()
    bot.store.close()


def test_race_submit_stop_fails_because_position_already_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test race: stop submit fails, but position is already closed so no emergency close needed."""
    bot = _make_bot(tmp_path, monkeypatch)
    cid = bot.store.insert_cycle("paper", bot.settings.config_hash, True, False, False)
    bot.store.insert_order(cid, "AAPL", "BUY", "limit", 10, 150.0, 140.0, 170.0, "coid-1", "filled")
    bot._save_known_positions({"AAPL": 10.0})

    bot.broker.reconcile = MagicMock(side_effect=[
        {"positions": {"AAPL": 10.0}, "open_orders": [], "unprotected_positions": ["AAPL"]},
        {"positions": {}, "open_orders": [], "unprotected_positions": []},
        {"positions": {}, "open_orders": [], "unprotected_positions": []},
    ])
    # Call sequence: 1) initial check, 2) pre-submit re-check, 3) post-error fallback reconcile
    bot.broker.get_existing_stop_quantities = MagicMock(side_effect=[{}, {}, {}, {}])
    bot.broker.submit_stop_order = MagicMock(side_effect=RuntimeError("insufficient qty"))
    bot.broker.close_position = MagicMock()

    assert bot._protection_check() is True
    bot.broker.close_position.assert_not_called()
    bot.notify.send_alert.assert_not_called()
    bot.store.close()


def test_mixed_already_protected_and_missing_stop_only_alerts_and_closes_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    cid = bot.store.insert_cycle("paper", bot.settings.config_hash, True, False, False)
    bot.store.insert_order(cid, "AAPL", "BUY", "limit", 10, 150.0, 140.0, 170.0, "coid-1", "filled")
    bot.store.insert_order(cid, "MSFT", "BUY", "limit", 5, 300.0, 285.0, 330.0, "coid-2", "filled")
    bot._save_known_positions({"AAPL": 10.0, "MSFT": 5.0})

    # Subcase A: AAPL recovered, MSFT already protected -> alert only mentions AAPL
    bot.broker.reconcile = MagicMock(side_effect=[
        {"positions": {"AAPL": 10.0, "MSFT": 5.0}, "open_orders": [], "unprotected_positions": ["AAPL", "MSFT"]},
        {"positions": {"AAPL": 10.0, "MSFT": 5.0}, "open_orders": [], "unprotected_positions": []},
    ])
    bot.broker.get_existing_stop_quantities = MagicMock(return_value={"MSFT": 5.0})
    bot.broker.submit_stop_order = MagicMock()
    bot.broker.close_position = MagicMock()

    assert bot._protection_check() is True
    bot.broker.submit_stop_order.assert_called_once()
    assert bot.broker.submit_stop_order.call_args.kwargs["symbol"] == "AAPL"
    bot.notify.send_alert.assert_called_once()
    kind, msg = bot.notify.send_alert.call_args[0]
    assert kind == "Stop Re-submitted"
    assert "AAPL" in msg and "MSFT" not in msg

    # Subcase B: AAPL fails recheck while MSFT also flagged by lagging reconcile -> ONLY AAPL closed
    bot.notify.send_alert.reset_mock()
    bot.broker.reconcile = MagicMock(side_effect=[
        {"positions": {"AAPL": 10.0, "MSFT": 5.0}, "open_orders": [], "unprotected_positions": ["AAPL", "MSFT"]},
        {"positions": {"AAPL": 10.0, "MSFT": 5.0}, "open_orders": [], "unprotected_positions": ["AAPL", "MSFT"]},
    ])
    bot.broker.get_existing_stop_quantities = MagicMock(return_value={"MSFT": 5.0})
    bot.broker.submit_stop_order = MagicMock()
    bot.broker.close_position = MagicMock()

    assert bot._protection_check() is False
    bot.broker.close_position.assert_called_once_with("AAPL")
    bot.store.close()


# ---------------------------------------------------------------------------
# End-to-end safety check & cycle tests with real Broker + mocked TradingClient
# ---------------------------------------------------------------------------

def test_safety_checks_and_cycle_do_not_pause_during_bracket_fill_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(broker_mod, "UNPROTECTED_RECHECK_DELAY", 0.0)
    bot = _make_bot(tmp_path, monkeypatch)
    cid = bot.store.insert_cycle("paper", bot.settings.config_hash, True, False, False)
    bot.store.insert_order(cid, "AAPL", "BUY", "limit", 10, 150.0, 140.0, 170.0, "coid-1", "submitted")

    bot.high_water_mark = 100_000.0
    bot.broker.get_clock = MagicMock(return_value=BrokerClock(
        is_open=True, minutes_since_open=60, minutes_to_close=120, next_open=None, next_close=None,
    ))

    sl_leg = _alpaca_order("AAPL", OrderSide.SELL, 10, stop_price=140.0, status=OrderStatus.NEW, order_id="sl1")
    parent_filled = _alpaca_order(
        "AAPL", OrderSide.BUY, 10, filled_qty=10, limit_price=150.0,
        status=OrderStatus.FILLED, order_id="p1", client_order_id="coid-1",
    )
    parent_filled.filled_at = datetime.now(timezone.utc)
    parent_filled.filled_avg_price = "149.90"
    parent_filled.legs = [sl_leg]

    trading = MagicMock()
    bot.broker._trading = trading
    trading.get_order_by_client_id.return_value = parent_filled
    trading.get_account.return_value = _alpaca_account(100_000.0)
    trading.get_all_positions.return_value = [_alpaca_position("AAPL", 10)]

    # Simulate get_orders calls:
    # 1. _cancel_stale_entry_orders -> get_account -> get_orders(nested=True) -> []
    # 2. _account_snapshot -> get_account (nested=True) + get_account_flat (nested=False) -> [sl_leg]
    # 3. _protection_check -> reconcile:
    #    pass 1: nested=True ([]), nested=False ([])   <-- race lag!
    #    pass 2: nested=True ([]), nested=False ([])   <-- still lagging!
    #    pass 3: nested=True ([sl_leg]), nested=False ([sl_leg]) <-- activated!
    trading.get_orders.side_effect = [
        [],
        [sl_leg], [sl_leg],
        [], [],
        [], [],
        [sl_leg], [sl_leg],
    ]

    bot._run_safety_checks()

    assert bot.paused is False
    trading.submit_order.assert_not_called()
    trading.close_position.assert_not_called()
    alerts = bot.store.fetch_all("SELECT kind, message FROM alerts")
    assert alerts == []

    # Now test _run_cycle when even reconcile's 3 passes lagged, and
    # _recover_unprotected_positions's get_existing_stop_quantities() catches the leg!
    bot.data.prefetch_daily_bars = MagicMock()
    bot.data.get_indicators = MagicMock(return_value={
        "last_close": 150.0, "rsi": 50.0, "macd": 0.1, "atr": 3.0,
    })
    bot.fred.get_vix = MagicMock(return_value=None)
    bot.ws.get_quote = MagicMock(return_value={"ask_price": 150.0, "bid_price": 149.9})
    bot.ws.quote_age_seconds = MagicMock(return_value=1.0)
    bot.ws.is_healthy = MagicMock(return_value=True)
    bot.llms[0][1].propose = MagicMock(return_value=LLMResult(
        text='[{"action":"HOLD","ticker":"AAPL","reasoning":"hold"},{"action":"HOLD","ticker":"MSFT","reasoning":"hold"}]',
        input_tokens=10, output_tokens=10,
    ))

    trading.get_orders.side_effect = [
        [],                    # _cancel_stale_entry_orders -> get_account
        [sl_leg], [sl_leg],    # _account_snapshot -> get_account + get_account_flat
        [], [],                # reconcile #1 pass 1
        [], [],                # reconcile #1 pass 2
        [], [],                # reconcile #1 pass 3 -> reports AAPL unprotected
        [sl_leg],              # _recover_unprotected_positions -> get_existing_stop_quantities -> sees sl_leg!
        [sl_leg], [sl_leg],    # final_rec -> sees sl_leg -> unprotected=[]
    ]

    bot._run_cycle()

    assert bot.paused is False
    trading.submit_order.assert_not_called()
    trading.close_position.assert_not_called()
    alerts = bot.store.fetch_all("SELECT kind, message FROM alerts")
    assert alerts == []
    bot.store.close()


def test_partial_fill_cancelled_remainder_preserves_stop_and_known_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    cid = bot.store.insert_cycle("paper", bot.settings.config_hash, True, False, False)
    bot.store.insert_order(cid, "AAPL", "BUY", "limit", 10, 150.0, 140.0, 170.0, "coid-part", "submitted")

    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
    bot.broker.get_account = MagicMock(return_value=BrokerAccount(
        equity=100_000.0, cash=99_400.0, buying_power=99_400.0,
        positions={"AAPL": {"qty": 4.0, "avg_entry_price": 150.0}},
        open_orders=[{
            "id": "ord-part", "client_order_id": "coid-part", "symbol": "AAPL",
            "side": "buy", "filled_qty": 4.0, "created_at": old_ts,
        }],
        daily_start_equity=100_000.0, high_water_mark=100_000.0,
    ))
    bot.broker.cancel_order = MagicMock()

    cancelled = bot._cancel_stale_entry_orders()
    assert cancelled == 1
    # Should stay 'submitted' until _sync_orders records the partial fill
    assert bot.store.get_orders_by_status("submitted")[0]["client_order_id"] == "coid-part"

    bot.broker.get_order_by_client_id = MagicMock(return_value=SimpleNamespace(
        status="canceled",
        filled_at=datetime.now(timezone.utc),
        filled_qty="4",
        filled_avg_price="150.0",
        legs=[SimpleNamespace(stop_price="140.0", status="new")],
    ))
    bot._sync_orders()

    assert bot.store.get_latest_stop_for_symbol("AAPL") == 140.0
    assert bot._load_known_positions() == {"AAPL": 4.0}
    bot.store.close()
