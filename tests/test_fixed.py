"""Holdings kept at a fixed number of shares or a fixed amount instead of a % target."""

from datetime import date

import pytest
import yaml
from helpers import PRICES, make_config, on_target_positions, raw_config, snapshot

from rebalancer.config import ConfigError, load_config, parse_config, portfolio_problems
from rebalancer.execute import safety_problems
from rebalancer.models import BUY, SELL, Order, Plan
from rebalancer.planner import CONTRIBUTION, REBALANCE, build_plan
from rebalancer.portfolio import Draft, DraftError, save_portfolio

FEB = date(2027, 2, 5)
PRICES_CSPX = {**PRICES, "CSPX": 500.0}


def fixed_raw(fixed: list[dict], vwra: float = 40) -> dict:
    raw = raw_config()
    raw["instruments"]["CSPX"] = {"name": "CSPX", "conid": 7}
    raw["allocations"]["core"][0]["target"] = vwra
    raw["fixed"] = fixed
    return raw


def test_fixed_holdings_are_read_as_shares_or_amount():
    cfg = make_config(fixed_raw([{"symbol": "CSPX", "shares": 4, "label": "S&P"}], vwra=20))
    (f,) = cfg.fixed
    assert (f.symbol, f.shares, f.amount, f.mode, f.label) == ("CSPX", 4.0, None, "shares", "S&P")
    assert "CSPX" not in cfg.exit_symbols  # kept, not sold off as an exit
    with pytest.raises(ConfigError, match="하나만"):
        parse_config(fixed_raw([{"symbol": "CSPX", "shares": 4, "amount": 100}]))


def test_fixed_holding_rules():
    ok = parse_config(fixed_raw([{"symbol": "CSPX", "amount": 2000}], vwra=20))
    assert portfolio_problems(ok) == []  # % targets may add up to less than 100
    over = parse_config(fixed_raw([{"symbol": "CSPX", "amount": 2000}], vwra=50))
    assert any("100%보다 작아야" in p for p in portfolio_problems(over))
    both = parse_config(fixed_raw([{"symbol": "VWRA", "amount": 2000}], vwra=20))
    assert any("둘 중 하나만" in p for p in portfolio_problems(both))
    zero = parse_config(fixed_raw([{"symbol": "CSPX", "shares": 0}], vwra=20))
    assert any("0보다 커야" in p for p in portfolio_problems(zero))
    unknown = parse_config(fixed_raw([{"symbol": "QQQM", "shares": 1}], vwra=20))
    assert any("instruments에 없는" in p for p in portfolio_problems(unknown))


def test_fixed_shares_are_bought_up_to_the_count():
    cfg = make_config(fixed_raw([{"symbol": "CSPX", "shares": 4}], vwra=20))
    plan = build_plan(cfg, snapshot(10000, prices=PRICES_CSPX), FEB)
    buy = next(o for o in plan.orders if o.symbol == "CSPX")
    assert buy.side == BUY and buy.quantity == 4  # the limit's buffer does not cost a share
    held_three = build_plan(cfg, snapshot(600, {"CSPX": 3}, prices=PRICES_CSPX), FEB)
    assert next(o for o in held_three.orders if o.symbol == "CSPX").quantity == 1
    assert plan.target_weights["CSPX"] == pytest.approx(2000 / (10000 - cfg.rules.cash_reserve))


def test_fixed_shares_are_never_sold_and_never_trigger_a_rebalance():
    cfg = make_config(fixed_raw([{"symbol": "CSPX", "shares": 4}], vwra=20))
    snap = snapshot(0, {"CSPX": 60}, prices=PRICES_CSPX)  # 30,000 held against 4 shares
    plan = build_plan(cfg, snap, FEB)
    assert plan.mode == CONTRIBUTION
    forced = build_plan(cfg, snap, FEB, force_mode=REBALANCE)
    assert not [o for o in forced.orders if o.side == SELL and o.symbol == "CSPX"]


def test_fixed_amount_is_trimmed_in_a_rebalance_only():
    cfg = make_config(fixed_raw([{"symbol": "CSPX", "amount": 2000}], vwra=20))
    positions = {s: int(q * 0.8) for s, q in on_target_positions(25000).items()}
    positions["VWRA"] = int(positions["VWRA"] / 2)  # VWRA is 20% here, not 40%
    positions["CSPX"] = 10  # 5,000 against 2,000
    snap = snapshot(100, positions, prices=PRICES_CSPX)
    # Far over its amount: that drift starts a rebalance, which sells the excess.
    plan = build_plan(cfg, snap, FEB)
    assert plan.mode == REBALANCE and "CSPX" in plan.reason
    sell = next(o for o in plan.orders if o.symbol == "CSPX")
    assert sell.side == SELL and sell.quantity == 6  # back down to about 2,000
    # A small account never sells: contributions fix the weights.
    small = make_config(fixed_raw([{"symbol": "CSPX", "amount": 2000}], vwra=20), min_value_for_rebalance=50000)
    assert not [o for o in build_plan(small, snap, FEB).orders if o.side == SELL]


def test_percent_targets_are_scaled_to_what_the_fixed_part_leaves():
    # % targets add up to 100 while the fixed amount takes about 20% of the account.
    cfg = make_config(fixed_raw([{"symbol": "CSPX", "amount": 2000}]))
    plan = build_plan(cfg, snapshot(10000, prices=PRICES_CSPX), FEB)
    assert any("줄여서" in w for w in plan.warnings)
    assert sum(plan.target_weights.values()) == pytest.approx(1.0)
    assert plan.target_weights["VWRA"] == pytest.approx(0.4 * (1 - plan.target_weights["CSPX"]))


def test_percent_targets_that_fit_are_left_alone():
    cfg = make_config(fixed_raw([{"symbol": "CSPX", "amount": 1996}], vwra=20))
    plan = build_plan(cfg, snapshot(10000, prices=PRICES_CSPX), FEB)
    assert not any("비율대로" in w for w in plan.warnings)
    assert plan.target_weights["VWRA"] == pytest.approx(0.20)


def test_selling_a_fixed_share_count_is_refused():
    cfg = make_config(fixed_raw([{"symbol": "CSPX", "shares": 4}], vwra=20))
    snap = snapshot(0, {"CSPX": 10}, prices=PRICES_CSPX)
    plan = Plan(CONTRIBUTION, "", 5000, 0, [Order("CSPX", SELL, 2, 500.0, 2.0)], {}, {}, {}, 0)
    assert any("팔지 않아요" in p for p in safety_problems(cfg, plan, snap))


def test_draft_adds_and_saves_a_fixed_holding(tmp_path):
    raw = fixed_raw([])
    (tmp_path / "config.yaml").write_text("base_currency: USD\nportfolio_file: portfolio.yaml\n", encoding="utf-8")
    portfolio = {"instruments": raw["instruments"], "allocations": raw["allocations"]}
    (tmp_path / "portfolio.yaml").write_text(yaml.safe_dump(portfolio, allow_unicode=True), encoding="utf-8")
    cfg = load_config(tmp_path / "config.yaml")

    draft = Draft(cfg)
    draft.set_allocation("core", "VWRA", target=20)
    assert draft.set_fixed("CSPX", mode="amount", value=2000, label="S&P") == "CSPX 고정 $2,000 추가"
    assert draft.set_fixed("CSPX", mode="shares", value=4) == "CSPX 고정 4주 (기존 $2,000)"
    assert [c["text"] for c in draft.changes() if c["key"] == "fixed:CSPX"] == ["CSPX 고정 4주 추가"]
    with pytest.raises(DraftError, match="% 목표가 있는"):
        draft.set_fixed("VWRA", mode="shares", value=1)
    assert draft.evaluate()[1] == []

    saved = save_portfolio(cfg, draft.portfolio)
    assert [(f.symbol, f.shares, f.label) for f in saved.fixed] == [("CSPX", 4.0, "S&P")]
    assert "fixed:" in (tmp_path / "portfolio.yaml").read_text(encoding="utf-8")
    assert Draft(saved).changes() == []


def test_a_fixed_amount_below_one_share_says_why_nothing_is_bought():
    prices = {**PRICES, "CSPX": 1636.2}
    cfg = make_config(fixed_raw([{"symbol": "CSPX", "amount": 1197}], vwra=20))
    plan = build_plan(cfg, snapshot(1200, prices=prices), FEB)
    assert not [o for o in plan.orders if o.symbol == "CSPX"]
    assert any(w.startswith("CSPX: 1주 가격") and "주 수로 고정" in w for w in plan.warnings)


def test_a_fixed_holding_short_of_cash_or_below_the_minimum_order_is_explained():
    cfg = make_config(fixed_raw([{"symbol": "CSPX", "shares": 2}], vwra=20))
    plan = build_plan(cfg, snapshot(300, prices=PRICES_CSPX), FEB)
    assert any(w.startswith("CSPX: 쓸 수 있는 현금") for w in plan.warnings)
    cheap = {**PRICES, "CSPX": 50.0}
    plan = build_plan(make_config(fixed_raw([{"symbol": "CSPX", "shares": 1}], vwra=20)), snapshot(5000, prices=cheap), FEB)
    assert any("최소 주문 금액" in w and w.startswith("CSPX") for w in plan.warnings)


def test_a_plan_without_any_order_says_what_stood_in_the_way():
    expensive = {s: 4000.0 for s in PRICES}
    plan = build_plan(make_config(), snapshot(3000, prices=expensive), FEB)
    assert plan.orders == []
    assert any("1주 가격" in w for w in plan.warnings)
