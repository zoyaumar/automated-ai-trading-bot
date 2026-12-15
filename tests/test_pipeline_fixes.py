"""Unit tests covering pre-deployment fixes across notify, broker, store, main, and scripts."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
from alpaca.trading.enums import OrderSide, TimeInForce

from bot.broker import Broker, BrokerAccount, BrokerClock, MarketCalendar
from bot.llm.base import LLMResult
from bot.main import ET, TradingBot
from bot.notify import TelegramClient
from bot.risk import AccountSnapshot
from bot.store import Store
from scripts.audit import run_audit
from scripts.reset_drawdown import reset_drawdown


# ---------------------------------------------------------------------------
# notify.py: HTTP 400 formatting fallback
# ---------------------------------------------------------------------------

def test_telegram_400_formatting_falls_back_to_plain_text() -> None:
    client = TelegramClient(bot_token="fake:TOKEN", chat_id="123")
    calls: list[dict] = []

    def fake_post(url, json=None, timeout=None):
        calls.append(json)
        resp = MagicMock(spec=requests.Response)
        if len(calls) == 1:
            resp.status_code = 400
            resp.json.return_value = {
                "ok": False,
                "description": "Bad Request: can't parse entities: Unexpected end tag",
            }
        else:
            resp.status_code = 200
        return resp

    with patch("bot.notify.requests.post", side_effect=fake_post):
        ok = client.send_message("<b>broken<tag></b>")

    assert ok is True
    assert len(calls) == 2
    assert calls[0]["parse_mode"] == "HTML"
    assert "parse_mode" not in calls[1]
    assert "<b>" not in calls[1]["text"]


def test_telegram_400_non_formatting_does_not_retry() -> None:
    client = TelegramClient(bot_token="fake:TOKEN", chat_id="123")
    resp = MagicMock(spec=requests.Response)
    resp.status_code = 400
    resp.json.return_value = {"ok": False, "description": "Bad Request: chat not found"}

    with patch("bot.notify.requests.post", return_value=resp) as mock_post:
        ok = client.send_message("<b>hello</b>")

    assert ok is False
    assert mock_post.call_count == 1


# ---------------------------------------------------------------------------
# broker.py: GTC bracket default, submit_stop_order, HWM history
# ---------------------------------------------------------------------------

def test_broker_submit_bracket_defaults_to_gtc() -> None:
    broker = Broker("k", "s", paper=True)
    submitted_reqs = []
    broker._trading = MagicMock()
    broker._trading.submit_order.side_effect = lambda r: (
        submitted_reqs.append(r),
        SimpleNamespace(id="test-order-id", client_order_id=r.client_order_id),
    )[1]

    broker.submit_bracket_order(
        symbol="AAPL", qty=5, entry_price=150.0, stop_price=140.0, target_price=170.0,
        client_order_id="paper-c1-AAPL-buy",
    )
    assert submitted_reqs[0].time_in_force == TimeInForce.GTC


def test_broker_replace_stop_order() -> None:
    broker = Broker("k", "s", paper=True)
    broker._trading = MagicMock()
    broker._trading.replace_order_by_id.return_value = SimpleNamespace(id="new-stop-id")

    res = broker.replace_stop_order("sl-1", 104.567)
    assert res.id == "new-stop-id"
    order_id, req = broker._trading.replace_order_by_id.call_args[0]
    assert order_id == "sl-1"
    assert req.stop_price == 104.57


def test_broker_submit_stop_order() -> None:
    broker = Broker("k", "s", paper=True)
    submitted_reqs = []
    broker._trading = MagicMock()
    broker._trading.submit_order.side_effect = lambda r: (submitted_reqs.append(r), SimpleNamespace(client_order_id=r.client_order_id))[1]

    broker.submit_stop_order("AAPL", qty=5, stop_price=140.123, client_order_id="stop-1")
    req = submitted_reqs[0]
    assert req.side == OrderSide.SELL
    assert req.stop_price == 140.12
    assert req.time_in_force == TimeInForce.GTC


def test_broker_get_peak_equity_from_history() -> None:
    broker = Broker("k", "s", paper=True)
    broker._trading = MagicMock()
    broker._trading.get_portfolio_history.return_value = SimpleNamespace(
        equity=[100_000.0, 108_500.0, None, 104_000.0]
    )
    assert broker.get_peak_equity_from_history() == 108_500.0

    broker._trading.get_portfolio_history.side_effect = requests.ConnectionError("down")
    assert broker.get_peak_equity_from_history() is None


# ---------------------------------------------------------------------------
# TradingBot helper tests (isolated with tmp_path DB + mocked clients)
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
                {
                    "name": "backup", "provider": "openai_compat",
                    "base_url": "https://backup.example/v1", "model": "m2",
                    "api_key_env": "TEST_BACKUP_KEY",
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
    monkeypatch.setenv("TEST_BACKUP_KEY", "k2")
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


def test_llm_json_retry_and_provider_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    cid = bot.store.insert_cycle("paper", bot.settings.config_hash, True, False, False)

    primary_llm = bot.llms[0][1]
    backup_llm = bot.llms[1][1]

    # Case 1: primary returns garbage then valid JSON on nudge retry
    primary_llm.propose = MagicMock(side_effect=[
        LLMResult(text="oops not json", input_tokens=5, output_tokens=5),
        LLMResult(text='[{"action":"HOLD","ticker":"AAPL","reasoning":"ok"}]', input_tokens=6, output_tokens=6),
    ])
    parsed = bot._propose_with_fallback(cid, "prompt", ["AAPL"])
    assert parsed is not None and parsed.parsed_ok is True and parsed.retry_used is True

    # Case 2: primary raises, falls back to backup
    primary_llm.propose = MagicMock(side_effect=RuntimeError("rate limited"))
    backup_llm.propose = MagicMock(return_value=LLMResult(
        text='[{"action":"HOLD","ticker":"AAPL","reasoning":"from backup"}]',
        input_tokens=4, output_tokens=4,
    ))
    parsed2 = bot._propose_with_fallback(cid, "prompt", ["AAPL"])
    assert parsed2 is not None and parsed2.proposals[0].reasoning == "from backup"
    bot.store.close()


def test_cancel_stale_entry_orders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    cid = bot.store.insert_cycle("paper", bot.settings.config_hash, True, False, False)
    bot.store.insert_order(cid, "AAPL", "BUY", "limit", 10, 150.0, 140.0, 170.0, "coid-old", "submitted")
    bot.store.insert_order(cid, "MSFT", "BUY", "limit", 5, 300.0, 285.0, 330.0, "coid-new", "submitted")

    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
    new_ts = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    bot.broker.get_account = MagicMock(return_value=BrokerAccount(
        equity=100_000.0, cash=100_000.0, buying_power=100_000.0,
        positions={},
        open_orders=[
            {"id": "ord-1", "client_order_id": "coid-old", "symbol": "AAPL", "side": "buy", "created_at": old_ts},
            {"id": "ord-2", "client_order_id": "coid-new", "symbol": "MSFT", "side": "buy", "created_at": new_ts},
            {"id": "ord-3", "client_order_id": "stop-1", "symbol": "NVDA", "side": "sell", "created_at": old_ts},
        ],
        daily_start_equity=100_000.0, high_water_mark=100_000.0,
    ))
    bot.broker.cancel_order = MagicMock()

    cancelled = bot._cancel_stale_entry_orders()
    assert cancelled == 1
    bot.broker.cancel_order.assert_called_once_with("ord-1")
    assert bot.store.get_orders_by_status("submitted")[0]["client_order_id"] == "coid-new"
    bot.store.close()


def test_sync_orders_records_fill_and_notifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    cid = bot.store.insert_cycle("paper", bot.settings.config_hash, True, False, False)
    bot.store.insert_order(cid, "AAPL", "BUY", "limit", 10, 150.0, 140.0, 170.0, "coid-fill", "submitted")

    filled_at = datetime.now(timezone.utc)
    bot.broker.get_order_by_client_id = MagicMock(return_value=SimpleNamespace(
        status="filled",
        filled_at=filled_at,
        filled_qty="10",
        filled_avg_price="149.95",
        legs=[SimpleNamespace(stop_price="140.0", status="held")],
    ))

    bot._sync_orders()
    rows = bot.store.fetch_all("SELECT * FROM orders WHERE client_order_id='coid-fill'")
    assert rows[0]["status"] == "filled"
    assert rows[0]["filled_at"] is not None
    assert rows[0]["stop_live_at"] is not None
    bot.notify.send_order_filled.assert_called_once_with("AAPL", "BUY", 10.0, 149.95)
    assert bot._load_known_positions() == {"AAPL": 10.0}
    bot.store.close()


def test_missing_stop_recovery_and_emergency_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    cid = bot.store.insert_cycle("paper", bot.settings.config_hash, True, False, False)
    bot.store.insert_order(cid, "AAPL", "BUY", "limit", 10, 150.0, 140.0, 170.0, "coid-1", "filled")
    bot._save_known_positions({"AAPL": 10.0})

    # Re-submit succeeds
    bot.broker.reconcile = MagicMock(side_effect=[
        {"positions": {"AAPL": 10.0}, "open_orders": [], "unprotected_positions": ["AAPL"]},
        {"positions": {"AAPL": 10.0}, "open_orders": [], "unprotected_positions": []},
        {"positions": {"AAPL": 10.0}, "open_orders": [], "unprotected_positions": []},
    ])
    # No existing stop legs initially
    bot.broker.get_existing_stop_quantities = MagicMock(return_value={})
    bot.broker.submit_stop_order = MagicMock()
    assert bot._protection_check() is True
    bot.broker.submit_stop_order.assert_called_once()

    # Re-submit fails -> closes position and returns False
    bot.broker.reconcile = MagicMock(return_value={
        "positions": {"AAPL": 10.0}, "open_orders": [], "unprotected_positions": ["AAPL"]
    })
    bot.broker.get_existing_stop_quantities = MagicMock(return_value={})
    bot.broker.submit_stop_order = MagicMock(side_effect=RuntimeError("insufficient qty"))
    bot.broker.close_position = MagicMock()
    assert bot._protection_check() is False
    bot.broker.close_position.assert_called_once_with("AAPL")

    bot.store.close()


def test_recovery_skips_when_bracket_stop_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that recovery skips submitting a new stop when bracket stop leg already exists."""
    bot = _make_bot(tmp_path, monkeypatch)
    cid = bot.store.insert_cycle("paper", bot.settings.config_hash, True, False, False)
    bot.store.insert_order(cid, "MSFT", "BUY", "limit", 5, 300.0, 285.0, 330.0, "coid-2", "filled")
    bot._save_known_positions({"MSFT": 5.0})

    # Reconcile: 1) initial check, 2) recheck after recovery, 3) final verification
    bot.broker.reconcile = MagicMock(side_effect=[
        {"positions": {"MSFT": 5.0}, "open_orders": [], "unprotected_positions": ["MSFT"]},
        {"positions": {"MSFT": 5.0}, "open_orders": [], "unprotected_positions": []},
        {"positions": {"MSFT": 5.0}, "open_orders": [], "unprotected_positions": []},
    ])
    bot.broker.get_existing_stop_quantities = MagicMock(return_value={"MSFT": 5.0})
    bot.broker.submit_stop_order = MagicMock()

    assert bot._protection_check() is True
    bot.broker.submit_stop_order.assert_not_called()  # Should NOT try to submit new stop
    bot.store.close()


def test_reconcile_external_activity_detects_manual_trade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    bot._save_known_positions({})
    rec = {
        "positions": {"NVDA": 5.0},
        "open_orders": [],
        "unprotected_positions": [],
    }
    assert bot._reconcile_external_activity(rec) is False
    alerts = bot.store.fetch_all("SELECT kind FROM alerts")
    assert alerts[-1]["kind"] == "Reconciliation Mismatch"
    bot.store.close()


def test_drawdown_halt_latch_and_reset_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    bot.high_water_mark = 100_000.0
    acct = AccountSnapshot(
        equity=84_000.0, cash=84_000.0, buying_power=84_000.0,
        positions={}, open_orders=[], daily_start_equity=100_000.0,
        high_water_mark=100_000.0,
    )
    bot._check_drawdown_halt(acct)
    assert bot.drawdown_suspended is True
    assert bot.store.get_state("drawdown_suspended") == "1"

    # /resume clears manual pause but preserves drawdown suspension
    bot._set_paused(True)
    bot._handle_command("/resume")
    assert bot.paused is False
    assert bot.drawdown_suspended is True
    bot.store.close()

    # reset_drawdown clears drawdown_suspended
    assert reset_drawdown(str(tmp_path / "data/bot.db"), confirm=True) is True
    s = Store(str(tmp_path / "data/bot.db"))
    assert s.get_state("drawdown_suspended") == "0"
    s.close()


def test_daily_summary_and_audit_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    cid = bot.store.insert_cycle("paper", bot.settings.config_hash, True, False, False)
    bot.store.insert_proposal(cid, "AAPL", "BUY", 0.8, 4.0, 8.0, "good")
    bot.store.insert_decision(cid, "AAPL", True, 10, 150.0, 144.0, 162.0, "approved", bot.settings.config_hash)
    bot.store.insert_order(cid, "AAPL", "BUY", "limit", 10, 150.0, 144.0, 162.0, "c1-aapl", "submitted")
    now_iso = datetime.now(timezone.utc).isoformat()
    bot.store.update_order_fill("c1-aapl", filled_at=now_iso, stop_live_at=now_iso)

    bot.broker.get_market_calendar = MagicMock(return_value=MarketCalendar(
        is_trading_day=True, is_holiday=False, open_time="09:30", close_time="00:00", is_early_close=False,
    ))
    bot.broker.get_account = MagicMock(return_value=BrokerAccount(
        equity=101_000.0, cash=90_000.0, buying_power=90_000.0,
        positions={"AAPL": {"qty": 10}}, open_orders=[],
        daily_start_equity=100_000.0, high_water_mark=101_000.0,
    ))
    bot.broker.get_account_flat = bot.broker.get_account
    bot.high_water_mark = 101_000.0

    clock = BrokerClock(is_open=False, minutes_since_open=None, minutes_to_close=None, next_open=None, next_close=None)
    bot._maybe_send_daily_summary(clock)
    bot.notify.send_daily_summary.assert_called_once()
    assert bot.store.get_state("last_summary_date") == datetime.now(ET).date().isoformat()
    bot.store.close()

    report = run_audit(str(tmp_path / "data/bot.db"))
    assert report["rule_violations"] == 0
    assert report["stop_coverage_issues"] == 0
    assert report["daily_summary_ok"] is True


# ---------------------------------------------------------------------------
# Risk budget and retry tests
# ---------------------------------------------------------------------------

def test_calculate_risk_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test _calculate_risk_budget returns correct open risk and available budget."""
    bot = _make_bot(tmp_path, monkeypatch)
    
    account = AccountSnapshot(
        equity=100_000.0,
        cash=50_000.0,
        buying_power=200_000.0,
        positions={
            "AAPL": {"qty": 10.0, "avg_entry_price": 150.0, "market_value": 1550.0, "unrealized_pl": 50.0},
            "MSFT": {"qty": 5.0, "avg_entry_price": 300.0, "market_value": 1600.0, "unrealized_pl": 100.0},
        },
        open_orders=[
            {"symbol": "AAPL", "qty": 10.0, "price": 150.0, "stop_price": 140.0, "side": "sell"},
            {"symbol": "MSFT", "qty": 5.0, "price": 300.0, "stop_price": 285.0, "side": "sell"},
        ],
        daily_start_equity=100_000.0,
        high_water_mark=100_000.0,
    )
    
    open_risk_pct, available_pct, max_total = bot._calculate_risk_budget(account)
    
    # Test config has max_total_open_risk_pct = 4
    assert max_total == 4.0
    assert open_risk_pct == pytest.approx(0.175, rel=0.01)
    assert available_pct == pytest.approx(3.825, rel=0.01)


def test_risk_budget_in_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that risk budget info appears in the prompt."""
    bot = _make_bot(tmp_path, monkeypatch)
    
    captured_prompt = {}
    
    def capture_prompt(cycle_id, prompt_text, tickers):
        captured_prompt["text"] = prompt_text
        return type('Parsed', (), {
            "proposals": [],
            "errors": [],
            "missing_tickers": [],
            "parsed_ok": True,
            "retry_used": False
        })()
    
    bot._propose_with_fallback = capture_prompt
    
    bot._account_snapshot = MagicMock(return_value=AccountSnapshot(
        equity=100_000.0,
        cash=50_000.0,
        buying_power=200_000.0,
        positions={"AAPL": {"qty": 10.0, "avg_entry_price": 150.0}},
        open_orders=[
            {"symbol": "AAPL", "qty": 10.0, "price": 150.0, "stop": 140.0, "side": "sell"},
        ],
        daily_start_equity=100_000.0,
        high_water_mark=100_000.0,
    ))
    
    bot._cancel_stale_entry_orders = MagicMock()
    bot._check_drawdown_halt = MagicMock()
    bot._protection_check = MagicMock(return_value=True)  # Skip reconcile
    bot.data.prefetch_daily_bars = MagicMock()
    bot.data.get_indicators = MagicMock(return_value={
        "last_close": 150.0, "rsi": 50.0, "macd": 0.1, "atr": 3.0
    })
    bot.fred.get_vix = MagicMock(return_value=None)
    bot.ws.get_quote = MagicMock(return_value={"ask_price": 150.0, "bid_price": 149.9})
    bot.ws.quote_age_seconds = MagicMock(return_value=1.0)
    bot.ws.is_healthy = MagicMock(return_value=True)
    bot.news.get_earnings_within_days = MagicMock(return_value={"AAPL": None})
    
    clock = BrokerClock(is_open=True, minutes_since_open=60, minutes_to_close=120, next_open=None, next_close=None)
    bot.broker.get_clock = MagicMock(return_value=clock)
    bot.broker.get_account = MagicMock(return_value=BrokerAccount(
        equity=100_000.0, cash=50_000.0, buying_power=200_000.0,
        positions={"AAPL": {"qty": 10.0, "avg_entry_price": 150.0}},
        open_orders=[{"symbol": "AAPL", "qty": 10.0, "price": 150.0, "stop": 140.0, "side": "sell"}],
        daily_start_equity=100_000.0, high_water_mark=100_000.0,
    ))
    bot.broker.get_account_flat = bot.broker.get_account
    
    bot._run_cycle()
    
    prompt_text = captured_prompt.get("text", "")
    
    assert "PORTFOLIO RISK BUDGET" in prompt_text
    assert "Available for new trades" in prompt_text
    assert "AAPL" in prompt_text
    assert "10.0 shares" in prompt_text
    
    bot.store.close()


def test_risk_retry_on_total_open_risk_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that LLM retries with risk budget info when BUY rejected due to risk budget."""
    bot = _make_bot(tmp_path, monkeypatch)
    
    call_count = [0]
    primary_llm = bot.llms[0][1]
    
    def mock_propose(system, user):
        call_count[0] += 1
        if call_count[0] == 1:
            return LLMResult(
                text='[{"action":"BUY","ticker":"AAPL","confidence":0.7,"stop_loss_pct":4.0,"take_profit_pct":10.0,"reasoning":"good setup"}]',
                input_tokens=10, output_tokens=10
            )
        else:
            return LLMResult(
                text='[{"action":"CLOSE","ticker":"WMT","reasoning":"free risk"},{"action":"BUY","ticker":"AAPL","confidence":0.7,"stop_loss_pct":4.0,"take_profit_pct":10.0,"reasoning":"better setup"}]',
                input_tokens=10, output_tokens=10
            )
    
    primary_llm.propose = mock_propose
    
    bot._account_snapshot = MagicMock(return_value=AccountSnapshot(
        equity=100_000.0,
        cash=10_000.0,
        buying_power=20_000.0,
        positions={"WMT": {"qty": 100.0, "avg_entry_price": 120.0}},
        open_orders=[
            {"symbol": "WMT", "qty": 100.0, "price": 120.0, "stop": 115.0, "side": "sell"},
        ],
        daily_start_equity=100_000.0,
        high_water_mark=100_000.0,
    ))
    
    call_count_validate = [0]
    
    from bot.risk import Decision

    def mock_validate(proposal, account, market, cfg):
        call_count_validate[0] += 1
        if call_count_validate[0] == 1 and proposal.ticker == "AAPL" and proposal.action == "BUY":
            return Decision(approved=False, reasons=["total open risk 22.0% > limit 20.0%"])
        if proposal.action == "CLOSE":
            return Decision(approved=True, reasons=["close approved"])
        return Decision(approved=True, shares=10, entry=150.0, stop=144.0, target=165.0, reasons=["approved"])

    monkeypatch.setattr("bot.main.validate", mock_validate)
    
    bot._cancel_stale_entry_orders = MagicMock()
    bot._check_drawdown_halt = MagicMock()
    bot._protection_check = MagicMock(return_value=True)  # Skip reconcile
    bot.data.prefetch_daily_bars = MagicMock()
    bot.data.get_indicators = MagicMock(return_value={
        "last_close": 150.0, "rsi": 50.0, "macd": 0.1, "atr": 3.0
    })
    bot.fred.get_vix = MagicMock(return_value=None)
    bot.ws.get_quote = MagicMock(return_value={"ask_price": 150.0, "bid_price": 149.9})
    bot.ws.quote_age_seconds = MagicMock(return_value=1.0)
    bot.ws.is_healthy = MagicMock(return_value=True)
    bot.news.get_earnings_within_days = MagicMock(return_value={"AAPL": None, "WMT": None})
    bot._execute_close = MagicMock(return_value=True)
    bot._execute_buy = MagicMock(return_value=True)
    
    clock = BrokerClock(is_open=True, minutes_since_open=60, minutes_to_close=120, next_open=None, next_close=None)
    bot.broker.get_clock = MagicMock(return_value=clock)
    bot.broker.get_account = MagicMock(return_value=BrokerAccount(
        equity=100_000.0, cash=10_000.0, buying_power=20_000.0,
        positions={"WMT": {"qty": 100.0, "avg_entry_price": 120.0}},
        open_orders=[{"symbol": "WMT", "qty": 100.0, "price": 120.0, "stop": 115.0, "side": "sell"}],
        daily_start_equity=100_000.0, high_water_mark=100_000.0,
    ))
    bot.broker.get_account_flat = bot.broker.get_account
    
    bot._run_cycle()
    
    assert call_count[0] == 2, "LLM should be called twice (initial + retry)"
    bot._execute_close.assert_called_once_with("WMT")
    bot._execute_buy.assert_called_once()
    bot.store.close()


def test_broker_get_account_flat_includes_held_stops_and_excludes_inactive() -> None:
    """HELD bracket stop legs must be visible to _open_risk; closed orders must be filtered out."""
    from alpaca.trading.enums import OrderStatus, OrderType
    from bot.risk import _open_risk

    broker = Broker("k", "s", paper=True)
    broker._trading = MagicMock()
    broker._trading.get_account.return_value = SimpleNamespace(
        equity="100000", cash="89000", buying_power="380000", last_equity="100000",
    )
    broker._trading.get_all_positions.return_value = [
        SimpleNamespace(symbol="LLY", qty="8", avg_entry_price="1368.45", market_value="10737.92", unrealized_pl="-209.68"),
    ]
    broker._trading.get_orders.return_value = [
        SimpleNamespace(
            id="tp1", client_order_id="tp1", symbol="LLY", side=OrderSide.SELL,
            order_type=OrderType.LIMIT, order_class="bracket", time_in_force=TimeInForce.GTC,
            status=OrderStatus.NEW, qty="8", filled_qty="0", filled_avg_price=None,
            limit_price="1533.2", stop_price=None, created_at=None, submitted_at=None, filled_at=None, legs=[],
        ),
        SimpleNamespace(
            id="sl1", client_order_id="sl1", symbol="LLY", side=OrderSide.SELL,
            order_type=OrderType.STOP, order_class="bracket", time_in_force=TimeInForce.GTC,
            status=OrderStatus.HELD, qty="8", filled_qty="0", filled_avg_price=None,
            limit_price=None, stop_price="1307.33", created_at=None, submitted_at=None, filled_at=None, legs=[],
        ),
        SimpleNamespace(
            id="old-buy", client_order_id="old-buy", symbol="AAPL", side=OrderSide.BUY,
            order_type=OrderType.LIMIT, order_class="bracket", time_in_force=TimeInForce.GTC,
            status=OrderStatus.FILLED, qty="27", filled_qty="27", filled_avg_price="340.27",
            limit_price="340.72", stop_price=None, created_at=None, submitted_at=None, filled_at=None, legs=[],
        ),
    ]

    flat = broker.get_account_flat()
    assert len(flat.open_orders) == 2
    snap = AccountSnapshot(
        equity=flat.equity, cash=flat.cash, buying_power=flat.buying_power,
        positions=flat.positions, open_orders=flat.open_orders,
        daily_start_equity=flat.daily_start_equity, high_water_mark=flat.high_water_mark,
    )
    risk_dollars = _open_risk(snap, [])
    # 8 * (1368.45 - 1307.33) = $488.96 (~0.49%), NOT 8 * 1368.45 = $10,947.60 (~10.95%)
    assert risk_dollars == pytest.approx(8 * (1368.45 - 1307.33))


def test_recover_unprotected_skips_active_closing_market_sell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An in-flight SELL market close (e.g. partial fill) must not trigger Missing Stop + pause."""
    bot = _make_bot(tmp_path, monkeypatch)
    bot._save_known_positions({"AMZN": 40.0})
    bot.broker.get_existing_stop_quantities = MagicMock(return_value={})
    bot.broker.submit_stop_order = MagicMock()
    bot.broker.close_position = MagicMock()
    bot.broker.reconcile = MagicMock(return_value={
        "positions": {"AMZN": 9.0},
        "open_orders": [
            {
                "id": "close-1",
                "client_order_id": "14b1154d",
                "symbol": "AMZN",
                "side": "sell",
                "type": "market",
                "status": "partially_filled",
                "qty": 40.0,
                "filled_qty": 31.0,
            }
        ],
        "unprotected_positions": ["AMZN"],
    })

    ok = bot._protection_check()
    assert ok is True
    assert bot.paused is False
    bot.broker.submit_stop_order.assert_not_called()
    bot.broker.close_position.assert_not_called()
    assert bot.store.fetch_all("SELECT kind FROM alerts") == []
    bot.store.close()


def test_calculate_risk_budget_counts_pending_buys_with_limit_price(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    account = AccountSnapshot(
        equity=100_000.0,
        cash=90_000.0,
        buying_power=380_000.0,
        positions={},
        open_orders=[
            {
                "symbol": "AAPL",
                "side": "buy",
                "qty": 50.0,
                "limit_price": 200.0,
                "legs": [{"side": "sell", "stop_price": 190.0}],
            }
        ],
        daily_start_equity=100_000.0,
        high_water_mark=100_000.0,
    )
    open_risk_pct, available_pct, max_total = bot._calculate_risk_budget(account)
    assert open_risk_pct == pytest.approx(0.5)  # 50 * (200 - 190) / 100_000 = 0.5%
    assert available_pct == pytest.approx(max_total - 0.5)
    bot.store.close()


# ---------------------------------------------------------------------------
# Option B software trailing stop tests
# ---------------------------------------------------------------------------

def test_trailing_stop_waits_for_breakeven_and_ratchets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    bot.cfg["risk"]["trailing_stop_pct"] = 3.0
    bot.broker.replace_stop_order = MagicMock()

    def make_snap(cur_price: float, stop_price: float, tp_price: float = 120.0) -> AccountSnapshot:
        return AccountSnapshot(
            equity=100_000.0, cash=90_000.0, buying_power=380_000.0,
            positions={"AAPL": {"qty": 10.0, "avg_entry_price": 100.0, "current_price": cur_price}},
            open_orders=[
                {"id": "sl1", "symbol": "AAPL", "side": "sell", "type": "stop", "status": "held", "qty": 10.0, "stop_price": stop_price, "limit_price": None},
                {"id": "tp1", "symbol": "AAPL", "side": "sell", "type": "limit", "status": "new", "qty": 10.0, "stop_price": None, "limit_price": tp_price},
            ],
            daily_start_equity=100_000.0, high_water_mark=100_000.0,
        )

    # 1. Price at $102 (+2%): 102 * 0.97 = 98.94 < entry $100 -> wait (no tighten)
    assert bot._update_trailing_stops(make_snap(102.0, 95.0)) is False
    bot.broker.replace_stop_order.assert_not_called()
    assert bot._load_trailing_highs() == {"AAPL": 102.0}

    # 2. Price at $105 (+5%): 105 * 0.97 = 101.85 >= 100 -> raises stop 95 -> 101.85
    assert bot._update_trailing_stops(make_snap(105.0, 95.0)) is True
    bot.broker.replace_stop_order.assert_called_once_with("sl1", 101.85)

    # 3. Price pulls back to $103 -> high stays $105, stop never lowers
    bot.broker.replace_stop_order.reset_mock()
    assert bot._update_trailing_stops(make_snap(103.0, 101.85)) is False
    bot.broker.replace_stop_order.assert_not_called()
    assert bot._load_trailing_highs() == {"AAPL": 105.0}

    # 4. Tiny +$0.05 move ($105.05 -> 101.90, < 0.25% step) -> throttled
    assert bot._update_trailing_stops(make_snap(105.05, 101.85)) is False
    bot.broker.replace_stop_order.assert_not_called()

    # 5. Price rallies to $108 -> 108 * 0.97 = 104.76 -> raises stop 101.85 -> 104.76
    assert bot._update_trailing_stops(make_snap(108.0, 101.85)) is True
    bot.broker.replace_stop_order.assert_called_once_with("sl1", 104.76)

    # 6. Closed position is pruned from trailing_highs
    empty_snap = AccountSnapshot(100_000.0, 100_000.0, 400_000.0, {}, [], 100_000.0, 100_000.0)
    assert bot._update_trailing_stops(empty_snap) is False
    assert bot._load_trailing_highs() == {}
    bot.store.close()


def test_trailing_stop_replace_failure_does_not_pause_and_respects_tp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = _make_bot(tmp_path, monkeypatch)
    bot.cfg["risk"]["trailing_stop_pct"] = 3.0

    snap_tp = AccountSnapshot(
        equity=100_000.0, cash=90_000.0, buying_power=380_000.0,
        positions={"AAPL": {"qty": 10.0, "avg_entry_price": 100.0, "current_price": 110.0}},
        open_orders=[
            {"id": "sl1", "symbol": "AAPL", "side": "sell", "type": "stop", "status": "held", "qty": 10.0, "stop_price": 95.0, "limit_price": None},
            {"id": "tp1", "symbol": "AAPL", "side": "sell", "type": "limit", "status": "new", "qty": 10.0, "stop_price": None, "limit_price": 106.0},
        ],
        daily_start_equity=100_000.0, high_water_mark=100_000.0,
    )
    bot.broker.replace_stop_order = MagicMock()
    # candidate = 110 * 0.97 = 106.70 >= tp 106.0 -> skipped
    assert bot._update_trailing_stops(snap_tp) is False
    bot.broker.replace_stop_order.assert_not_called()

    # Now TP is higher ($120), replace fails -> returns False, bot stays unpaused
    snap_tp.open_orders[1]["limit_price"] = 120.0
    bot.broker.replace_stop_order = MagicMock(side_effect=RuntimeError("transient error"))
    assert bot._update_trailing_stops(snap_tp) is False
    assert bot.paused is False
    bot.store.close()
