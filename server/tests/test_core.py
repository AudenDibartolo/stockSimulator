"""Unit tests for the pure trading logic: indicators, accounting, rules and backtests."""

from __future__ import annotations

import pytest

from stocksim.accounting import account_snapshot, apply_fill, margin_call_needed, new_portfolio_state
from stocksim.backtest import run_backtest
from stocksim.errors import BadRequest, TradeError
from stocksim.indicators import Indicators, highest_before, return_stdev, rsi, sma
from stocksim.orders import is_triggered
from stocksim.rules.engine import Account, check_safety_exits, evaluate_condition, evaluate_symbol, size_action
from stocksim.rules.metrics import EvalContext
from stocksim.rules.templates import TEMPLATES, legacy_bot_to_config
from stocksim.rules.validate import validate_bot_config


def bars(closes, start=1_700_000_000):
    return [
        {"time": start + i * 86400, "open": c, "high": c, "low": c, "close": c, "volume": 1000 + i}
        for i, c in enumerate(closes)
    ]


def m(metric, period=None):
    return {"type": "metric", "metric": metric, **({"period": period} if period else {})}


def v(value):
    return {"type": "value", "value": value}


FLAT = {"left": m("position_qty"), "op": "eq", "right": v(0)}
LONG = {"left": m("position_qty"), "op": "gt", "right": v(0)}
ACCOUNT = Account(equity=10_000, buying_power=10_000, open_positions=0)


def config(rules, **extra):
    return validate_bot_config({"interval": "1d", "universe": {"source": "list", "symbols": ["AAA"]}, "rules": rules, **extra})


def ctx_for(closes, position=None):
    return EvalContext(
        candles=bars(closes), end=len(closes) - 1, position=position or {"qty": 0, "avgCost": 0}, bars_per_year=252
    )


# ---- indicators ------------------------------------------------------------------


def test_indicator_series():
    assert sma([1, 2, 3, 4], 2) == [None, 1.5, 2.5, 3.5]
    assert highest_before([1, 5, 3, 10], 3) == [None, None, None, 5]
    assert rsi([100 + i for i in range(30)], 14)[29] == 100
    assert return_stdev([10, 10, 10, 10], 3)[3] == 0


def test_indicators_memoize_series():
    ind = Indicators(bars([1, 2, 3, 4, 5]))
    assert ind.sma(2) is ind.sma(2)
    assert ind.bars_since(4, ind.times[1]) == 3
    assert ind.bars_since(4, None) is None


def test_ema_reacts_faster_than_sma():
    closes = [10] * 20 + [20] * 3
    ind = Indicators(bars(closes))
    assert ind.ema(10)[-1] > ind.sma(10)[-1]


# ---- accounting --------------------------------------------------------------------


def test_long_round_trip_tracks_cash_average_cost_and_pnl():
    p = new_portfolio_state(1000)
    apply_fill(p, symbol="A", side="buy", qty=2, price=100)
    apply_fill(p, symbol="A", side="buy", qty=2, price=200, commission=1)
    assert p["cash"] == 399
    assert p["positions"]["A"]["avgCost"] == 150
    fill = apply_fill(p, symbol="A", side="sell", qty=4, price=160, commission=1)
    assert fill.realized_pnl == 39
    assert p["cash"] == 1038
    assert "A" not in p["positions"]


def test_short_round_trip_profits_when_price_falls():
    p = new_portfolio_state(1000)
    apply_fill(p, symbol="S", side="short", qty=10, price=50)
    assert p["positions"]["S"]["qty"] == -10
    assert p["cash"] == 1500
    snap = account_snapshot(p, {"S": 40})
    assert snap.equity == 1100
    assert snap.buying_power == 1500 - 1.5 * 400
    fill = apply_fill(p, symbol="S", side="cover", qty=10, price=40)
    assert fill.realized_pnl == 100
    assert p["cash"] == 1100
    assert "S" not in p["positions"]


def test_shorting_is_limited_by_margin_and_blocks_mixing_directions():
    p = new_portfolio_state(1000)
    with pytest.raises(TradeError, match="buying power to short"):
        apply_fill(p, symbol="S", side="short", qty=41, price=50)
    apply_fill(p, symbol="S", side="short", qty=40, price=50)  # $2,000 short needs $1,000 margin
    with pytest.raises(TradeError, match="cover"):
        apply_fill(p, symbol="S", side="buy", qty=1, price=50)
    with pytest.raises(TradeError, match="Short"):
        apply_fill(p, symbol="S", side="sell", qty=1, price=50)
    with pytest.raises(TradeError, match="Insufficient buying power"):
        apply_fill(p, symbol="B", side="buy", qty=1, price=10)


def test_margin_call_below_30_percent_of_shorts():
    p = new_portfolio_state(1000)
    apply_fill(p, symbol="S", side="short", qty=40, price=50)  # cash 3000
    assert not margin_call_needed(p, {"S": 55})  # equity 800 >= 0.3 * 2200
    assert margin_call_needed(p, {"S": 60})  # equity 600 < 0.3 * 2400


def test_fractional_fills_leave_no_dust():
    p = new_portfolio_state(1000)
    apply_fill(p, symbol="A", side="buy", qty=0.1, price=10)
    apply_fill(p, symbol="A", side="buy", qty=0.2, price=10)
    apply_fill(p, symbol="A", side="sell", qty=0.3, price=10)
    assert "A" not in p["positions"]


def test_limit_and_stop_triggers_treat_cover_like_buy_and_short_like_sell():
    assert is_triggered({"type": "limit", "side": "buy", "limitPrice": 10}, 9.9)
    assert not is_triggered({"type": "limit", "side": "buy", "limitPrice": 10}, 10.1)
    assert is_triggered({"type": "stop", "side": "sell", "stopPrice": 10}, 9.5)
    assert is_triggered({"type": "limit", "side": "short", "limitPrice": 10}, 10.5)
    assert is_triggered({"type": "stop", "side": "cover", "stopPrice": 10}, 10.5)


# ---- validation & templates -----------------------------------------------------------


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda t: t["id"])
def test_every_template_validates(template):
    validate_bot_config(template["config"])


def test_validation_fills_defaults_and_reports_helpful_errors():
    cfg = config([{"when": {"conditions": [{"left": m("rsi"), "op": "lt", "right": v(30)}]},
                   "action": {"type": "buy", "sizing": "dollars", "amount": 100}}])
    assert cfg["rules"][0]["when"]["conditions"][0]["left"]["period"] == 14
    assert cfg["rules"][0]["name"] == "Rule 1"
    assert cfg["limits"]["maxPositions"] == 10
    with pytest.raises(BadRequest, match="isn't valid for Sell"):
        config([{"when": {}, "action": {"type": "sell", "sizing": "dollars", "amount": 5}}])
    with pytest.raises(BadRequest, match="Rule 1, condition 1: unknown metric"):
        config([{"when": {"conditions": [{"left": m("nope"), "op": "gt", "right": v(1)}]},
                 "action": {"type": "buy", "sizing": "shares", "amount": 1}}])
    with pytest.raises(BadRequest, match="at least one stock"):
        validate_bot_config({"universe": {"source": "list", "symbols": []}, "rules": []})
    with pytest.raises(BadRequest, match="must be a whole number"):
        config([{"when": {"conditions": [{"left": m("sma", 2.5), "op": "gt", "right": v(1)}]},
                 "action": {"type": "buy", "sizing": "shares", "amount": 1}}])


def test_legacy_bots_convert_to_valid_rule_configs():
    cfg = validate_bot_config(legacy_bot_to_config(
        {"name": "x", "strategy": "smaCrossover", "symbol": "AAPL", "interval": "1d", "params": {"fast": 5, "slow": 20}}
    ))
    assert cfg["rules"][0]["when"]["conditions"][0]["left"]["period"] == 5
    assert cfg["universe"]["symbols"] == ["AAPL"]


# ---- conditions & sizing --------------------------------------------------------------


def test_conditions_compare_metrics_and_detect_crosses():
    ctx = ctx_for([10, 10, 10, 10, 13])
    assert evaluate_condition({"left": m("price"), "op": "gt", "right": v(12)}, ctx)["pass"]
    assert evaluate_condition({"left": m("change_pct", 1), "op": "gte", "right": v(30)}, ctx)["pass"]
    assert evaluate_condition({"left": m("price"), "op": "crosses_above", "right": m("sma", 3)}, ctx)["pass"]
    later = ctx_for([10, 10, 10, 10, 13, 14])
    assert not evaluate_condition({"left": m("price"), "op": "crosses_above", "right": m("sma", 3)}, later)["pass"]
    text = evaluate_condition({"left": m("price"), "op": "gt", "right": v(12)}, ctx)["text"]
    assert text == "Price: $13.00 > $12.00"


def test_missing_data_never_passes():
    assert not evaluate_condition({"left": m("sma", 50), "op": "gt", "right": v(0)}, ctx_for([1, 2]))["pass"]
    assert not evaluate_condition({"left": m("market_cap"), "op": "gt", "right": v(0)}, ctx_for([1, 2]))["pass"]


def test_sizing_respects_buying_power_position_caps_and_max_positions():
    limits = {"maxPositions": 2, "maxPositionPct": 25}
    flat = {"qty": 0, "avgCost": 0}

    def size(action, position=flat, account=ACCOUNT):
        return size_action(action, price=10, position=position, account=account, limits=limits)

    assert size({"type": "buy", "sizing": "pct_equity", "amount": 50})["qty"] == 250
    assert size({"type": "buy", "sizing": "dollars", "amount": 1000}, account=Account(10_000, 300, 0))["qty"] == 30
    assert "maximum of 2" in size({"type": "buy", "sizing": "shares", "amount": 1}, account=Account(10_000, 10_000, 2))["error"]
    assert size({"type": "short", "sizing": "dollars", "amount": 1000}, account=Account(10_000, 200, 0))["qty"] == 40
    assert size({"type": "sell", "sizing": "pct_position", "amount": 50}, position={"qty": 7, "avgCost": 1})["qty"] == 3.5
    assert "No short" in size({"type": "cover", "sizing": "all"}, position={"qty": 7, "avgCost": 1})["error"]


def test_safety_exits_close_longs_and_shorts():
    limits = {"stopLossPct": 10, "takeProfitPct": 20}
    assert check_safety_exits(limits, {"qty": 5, "avgCost": 100}, 95) is None
    assert check_safety_exits(limits, {"qty": 5, "avgCost": 100}, 89)["side"] == "sell"
    assert check_safety_exits(limits, {"qty": -5, "avgCost": 100}, 112)["side"] == "cover"
    assert "Take-profit" in check_safety_exits(limits, {"qty": -5, "avgCost": 100}, 80)["reason"]


def test_evaluate_symbol_filters_gate_entries_and_first_matching_rule_fires():
    cfg = config(
        [
            {"name": "Buy", "when": {"conditions": [{"left": m("price"), "op": "gt", "right": v(5)}, FLAT]},
             "action": {"type": "buy", "sizing": "shares", "amount": 2}},
            {"name": "Also", "when": {"conditions": []}, "action": {"type": "buy", "sizing": "shares", "amount": 1}},
        ],
        universe={"source": "list", "symbols": ["AAA"],
                  "filters": {"conditions": [{"left": m("price"), "op": "lt", "right": v(100)}]}},
    )

    def run(closes, **kw):
        return evaluate_symbol(config=cfg, symbol="AAA", candles=bars(closes), account=ACCOUNT, bars_per_year=252, **kw)

    intent = run([10, 11])["intent"]
    assert (intent["side"], intent["qty"], intent["ruleId"]) == ("buy", 2, "r1")
    blocked = run([150, 151])
    assert blocked["intent"] is None
    assert "filters" in blocked["note"]
    bar_time = bars([10, 11])[1]["time"]
    assert run([10, 11], fired_rules={"r1": bar_time, "r2": bar_time})["intent"] is None


def test_cooldown_blocks_rules_after_a_trade():
    cfg = config([{"when": {"conditions": []}, "action": {"type": "buy", "sizing": "shares", "amount": 1}}],
                 limits={"cooldownBars": 3})
    candles = bars([10, 10, 10, 10])
    res = evaluate_symbol(config=cfg, symbol="AAA", candles=candles, account=ACCOUNT, bars_per_year=252,
                          last_trade_time=candles[1]["time"])
    assert res["intent"] is None
    assert "Cooling down" in res["rules"][0]["skipped"]


# ---- backtests -------------------------------------------------------------------------


def test_backtest_dca_on_a_schedule():
    cfg = config([{"when": {"conditions": [{"left": m("bars_since_trade"), "op": "gte", "right": v(2)}]},
                   "action": {"type": "buy", "sizing": "dollars", "amount": 100}}])
    r = run_backtest(config=cfg, histories=[{"symbol": "AAA", "candles": bars([10, 10, 10, 10, 20])}], starting_cash=1000)
    assert len(r["trades"]) == 3  # bars 0, 2 and 4
    assert r["metrics"]["finalValue"] == 700 + 25 * 20  # 10 + 10 + 5 shares
    assert r["metrics"]["benchmarkReturnPct"] == 100


def test_backtest_sma_crossover():
    cfg = config([
        {"when": {"conditions": [{"left": m("sma", 2), "op": "crosses_above", "right": m("sma", 4)}, FLAT]},
         "action": {"type": "buy", "sizing": "pct_equity", "amount": 100}},
        {"when": {"conditions": [{"left": m("sma", 2), "op": "crosses_below", "right": m("sma", 4)}, LONG]},
         "action": {"type": "sell", "sizing": "all"}},
    ])
    closes = [10, 10, 10, 10, 10, 12, 14, 16, 16, 12, 8, 6, 6]
    r = run_backtest(config=cfg, histories=[{"symbol": "AAA", "candles": bars(closes)}], starting_cash=1000)
    assert [t["side"] for t in r["trades"]] == ["buy", "sell"]


def test_backtest_shorting_a_falling_stock_is_profitable():
    cfg = config([
        {"when": {"conditions": [FLAT, {"left": m("bars_since_trade"), "op": "gt", "right": v(100)}]},
         "action": {"type": "short", "sizing": "dollars", "amount": 500}},
        {"when": {"conditions": [{"left": m("position_pnl_pct"), "op": "gte", "right": v(40)}]},
         "action": {"type": "cover", "sizing": "all"}},
    ])
    r = run_backtest(config=cfg, histories=[{"symbol": "AAA", "candles": bars([100, 90, 80, 70, 60])}], starting_cash=1000)
    assert [t["side"] for t in r["trades"]] == ["short", "cover"]
    assert r["metrics"]["finalValue"] > 1000
    assert r["metrics"]["benchmarkReturnPct"] < 0


def test_backtest_shares_cash_and_respects_max_positions():
    cfg = config(
        [{"when": {"conditions": [FLAT]}, "action": {"type": "buy", "sizing": "dollars", "amount": 100}}],
        universe={"source": "list", "symbols": ["AAA", "BBB", "CCC"]},
        limits={"maxPositions": 2},
    )
    r = run_backtest(
        config=cfg,
        histories=[{"symbol": s, "candles": bars([10, 10, 10])} for s in ["AAA", "BBB", "CCC"]],
        starting_cash=1000,
    )
    assert len(r["trades"]) == 2
    assert [s["trades"] for s in r["symbols"]] == [1, 1, 0]


def test_backtest_without_data_is_rejected():
    with pytest.raises(BadRequest):
        run_backtest(config=config([{"action": {"type": "buy", "sizing": "shares", "amount": 1}}]), histories=[])
