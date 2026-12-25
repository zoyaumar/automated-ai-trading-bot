"""Tests for prompt parsing and validation."""

from datetime import datetime
from zoneinfo import ZoneInfo

from bot.prompt import parse_proposals, extract_json, build_prompt, format_time_block

ET = ZoneInfo("America/New_York")


def test_parse_valid_list() -> None:
    raw = '[{"action":"BUY","ticker":"AAPL","confidence":0.8,"stop_loss_pct":5,"take_profit_pct":10,"reasoning":"test"}]'
    result = parse_proposals(raw)
    assert result.parsed_ok is True
    assert len(result.proposals) == 1
    assert result.proposals[0].ticker == "AAPL"


def test_parse_with_code_fences() -> None:
    raw = "```json\n[{\"action\":\"HOLD\",\"ticker\":\"MSFT\"}]\n```"
    result = parse_proposals(raw)
    assert result.parsed_ok is True
    assert result.proposals[0].action == "HOLD"


def test_parse_invalid_json() -> None:
    result = parse_proposals("not json at all")
    assert result.parsed_ok is False
    assert len(result.proposals) == 0


def test_parse_missing_fields_skipped() -> None:
    raw = '[{"action":"BUY"}, {"ticker":"AAPL","action":"CLOSE","stop_loss_pct":5,"take_profit_pct":10}]'
    result = parse_proposals(raw)
    assert len(result.proposals) == 1
    assert result.proposals[0].ticker == "AAPL"


def test_build_prompt() -> None:
    prompt = build_prompt(
        system_prompt="You are an analyst.",
        market_block="AAPL: RSI=50",
        holdings_block="AAPL: 10 shares",
        news_block=None,
        watchlist=["AAPL", "MSFT"],
    )
    assert "You are an analyst." in prompt
    assert "AAPL: RSI=50" in prompt
    assert "AAPL: 10 shares" in prompt
    assert "Include exactly one proposal for each of these tickers" in prompt
    assert "AAPL, MSFT" in prompt
    assert "=== SESSION TIME ===" not in prompt


def test_format_time_block_regular_half_day_and_error() -> None:
    regular = format_time_block(datetime(2026, 12, 25, 14, 15, tzinfo=ET))
    assert "Current time: 2:15 PM ET" in regular
    assert "Day of week: Friday" in regular
    assert "Date: 2026-12-25" in regular
    assert "Half-day (early close): No" in regular

    half_day = format_time_block(
        datetime(2026, 11, 27, 9, 45, tzinfo=ET),
        is_early_close=True,
        close_time="13:00",
        early_close_reason="Early close at 13:00",
    )
    assert "Current time: 9:45 AM ET" in half_day
    assert "Half-day (early close): Yes (Early close at 13:00)" in half_day

    unknown = format_time_block(
        datetime(2026, 12, 28, 10, 0, tzinfo=ET),
        calendar_error="API error",
    )
    assert "Half-day (early close): Unknown (calendar lookup failed)" in unknown


def test_build_prompt_includes_time_block() -> None:
    tb = format_time_block(datetime(2026, 12, 25, 14, 15, tzinfo=ET), is_early_close=False)
    prompt = build_prompt(
        system_prompt="You are an analyst.",
        market_block="AAPL: RSI=50",
        holdings_block="AAPL: 10 shares",
        news_block=None,
        watchlist=["AAPL"],
        time_block=tb,
    )
    assert "=== SESSION TIME ===" in prompt
    assert prompt.index("=== SESSION TIME ===") < prompt.index("=== MARKET DATA ===")
    assert "Current time: 2:15 PM ET" in prompt
    assert "Day of week: Friday" in prompt
    assert "Date: 2026-12-25" in prompt
    assert "Half-day (early close): No" in prompt