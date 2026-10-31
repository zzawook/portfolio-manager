"""Turns the account snapshot and the target weights into a list of limit orders.

Two modes:
- contribution: the monthly default. Buy the most underweight holdings with the
  cash on hand (at most `max_buy_orders`), never sell.
- rebalance: sell what is overweight, then buy what is underweight. Triggered when
  a holding is overweight by `drift_threshold_pp` or more, once a year in
  `annual_rebalance_month`, or on request. Skipped while the portfolio is smaller
  than `min_value_for_rebalance`, where contributions alone fix the weights.

Instruments that stay in the list without a target ("exits") count as a 0% target
while they are held: never bought, and sold in full at the next rebalance.

Fixed holdings are kept at a size instead of a weight: a number of shares (bought up
to it, never sold) or an amount of money (bought up to it, trimmed back in a
rebalance). The % targets are shares of the whole account; when they don't add up to
exactly what the fixed holdings leave, they are scaled in proportion to fill it.
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date
from typing import Optional

from .config import Config
from .models import BUY, SELL, AccountSnapshot, Order, Plan, Quote, round_to_tick

CONTRIBUTION = "contribution"
REBALANCE = "rebalance"
REBALANCE_BUYS = "rebalance-buys"

MODE_LABELS = {
    CONTRIBUTION: "정기 적립",
    REBALANCE: "리밸런싱",
    REBALANCE_BUYS: "리밸런싱 (매수 단계)",
}


class PlanError(RuntimeError):
    """Raised when a sensible plan cannot be built from the snapshot."""


def fx_cash(cfg: Config, snap: AccountSnapshot) -> tuple[float, list[str]]:
    """Base-currency cash that other-currency cash can provide through IBKR's automatic
    conversion, after the safety margin and the conversion markup, plus warnings."""
    notes: list[str] = []
    held = {c: a for c, a in snap.other_cash.items() if a > 0}
    if not held:
        return 0.0, notes
    listed = ", ".join(f"{c} {a:,.2f}" for c, a in held.items())
    if not cfg.rules.auto_fx:
        notes.append(f"{cfg.base_currency} 현금만 써요 (rules.auto_fx가 꺼져 있어요). 다른 통화 현금은 계산에서 뺐어요: {listed}.")
        return 0.0, notes
    keep = 1 - (cfg.rules.fx_buffer_pct + cfg.fees.auto_fx_pct) / 100
    total = 0.0
    for cur, amount in held.items():
        rate = snap.fx_rates.get(cur)
        if not rate or rate <= 0:
            notes.append(f"{cur} 환율을 받지 못해서 {cur} 현금은 이번 계산에서 뺐어요.")
            continue
        total += amount * rate * keep
    return round(max(total, 0.0), 2), notes


def spendable_cash(cfg: Config, snap: AccountSnapshot) -> float:
    """Base-currency cash plus what other currencies can provide (see fx_cash)."""
    return snap.cash + fx_cash(cfg, snap)[0]


def apply_pending(cfg: Config, snap: AccountSnapshot) -> tuple[AccountSnapshot, list[str]]:
    """Plan as if orders already sent had filled: open buys count as held and their cost
    (with the estimated fee) is set aside from cash; open sells no longer count as held."""
    if not snap.pending:
        return snap, []
    positions = dict(snap.positions)
    cash = snap.cash
    parts = []
    for p in snap.pending:
        if p.side == BUY:
            positions[p.symbol] = positions.get(p.symbol, 0.0) + p.quantity
            cash -= p.quantity * p.price + cfg.fees.estimate(p.quantity * p.price)
        else:
            positions[p.symbol] = max(0.0, positions.get(p.symbol, 0.0) - p.quantity)
        parts.append(f"{p.symbol} {'매수' if p.side == BUY else '매도'} {p.quantity:g}주")
    note = f"체결 대기 중인 주문이 있어요 ({', '.join(parts)}). 체결된 것으로 보고 계산했어요."
    return replace(snap, positions=positions, cash=cash, pending=[]), [note]


def build_plan(
    cfg: Config,
    snap: AccountSnapshot,
    today: date,
    last_rebalance_year: Optional[int] = None,
    force_mode: Optional[str] = None,
) -> Plan:
    if force_mode not in (None, REBALANCE, REBALANCE_BUYS):
        raise ValueError(f"unknown force_mode: {force_mode}")

    r = cfg.rules
    snap, pending_notes = apply_pending(cfg, snap)
    targets = {s: pct / 100 for s, pct in cfg.symbol_targets().items()}
    for f in cfg.fixed:
        targets[f.symbol] = 0.0  # set once prices and the total are known
    held_exits = [s for s in cfg.exit_symbols if snap.positions.get(s, 0) > 0]
    for sym in held_exits:
        targets[sym] = 0.0
    warnings: list[str] = list(pending_notes)

    marks: dict[str, float] = {}
    for sym in targets:
        q = snap.quotes.get(sym)
        mark = q.mark if q else None
        if mark is None or mark <= 0:
            if snap.positions.get(sym, 0) > 0:
                raise PlanError(f"{sym}: 보유 중인데 시세가 없어서 평가할 수 없어요.")
            warnings.append(f"{sym}: 시세가 없어서 이번 계획에서 빠졌어요.")
            continue
        marks[sym] = mark

    for desc in snap.unknown_positions:
        warnings.append(f"설정에 없는 종목을 보유 중이에요: {desc}. 계산에서 제외했어요.")

    converted, fx_notes = fx_cash(cfg, snap)
    warnings.extend(fx_notes)
    cash = snap.cash + converted

    values = {s: snap.positions.get(s, 0) * marks[s] for s in marks}
    invested = sum(values.values())
    total = invested + cash
    if total <= 0:
        raise PlanError("평가할 자산과 현금이 없어요.")

    current = {s: values.get(s, 0.0) / total for s in targets}
    cash_available = max(0.0, cash - r.cash_reserve)
    keep = _fit_fixed(cfg, targets, marks, values, invested + cash_available, warnings)

    if force_mode == REBALANCE_BUYS:
        mode, reason = REBALANCE_BUYS, "매도 체결 후 남은 현금으로 모자란 종목을 사요."
    else:
        mode, reason = _choose_mode(cfg, current, targets, invested, today, last_rebalance_year, force_mode, keep)

    if mode != REBALANCE:
        for sym in held_exits:
            warnings.append(
                f"{sym}: 목표에서 뺀 종목이에요. 매도는 리밸런싱 때 해요. 지금 정리하려면 매도 포함 리밸런싱으로 계산하세요."
            )

    if mode == REBALANCE:
        orders = _rebalance_orders(cfg, snap, targets, marks, values, invested + cash_available, warnings, keep)
    else:
        max_orders = r.max_buy_orders if mode == CONTRIBUTION else len(targets)
        orders, _ = _buy_orders(
            cfg, targets, marks, values, snap.quotes, invested + cash_available, cash_available, max_orders, warnings, ticks=snap.tick_rules
        )

    for o in orders:
        share = o.fee / o.notional * 100 if o.notional else 0.0
        if share >= cfg.fees.warn_pct:
            warnings.append(
                f"{o.symbol}: 주문 금액 대비 예상 수수료 비율이 {share:.1f}%예요 (주문 {o.notional:,.2f}, 수수료 약 {o.fee:,.2f}). "
                "작은 주문은 최소 수수료 때문에 비율이 커져요."
            )

    # What IBKR will convert from other currencies when the buys settle.
    buy_cost = sum(o.notional + o.fee for o in orders if o.side == BUY)
    sell_net = sum(o.notional - o.fee for o in orders if o.side == SELL)
    fx_needed = round(min(max(0.0, buy_cost - max(snap.cash, 0.0) - sell_net), buy_cost, converted), 2) if converted else 0.0
    fx_cost = round(fx_needed * cfg.fees.auto_fx_pct / 100, 2)

    projected, projected_cash = _project(targets, marks, values, cash, orders)
    return Plan(
        mode=mode,
        reason=reason,
        total_value=total,
        cash=cash,
        orders=orders,
        current_weights=current,
        target_weights=targets,
        projected_weights=projected,
        projected_cash=projected_cash,
        warnings=warnings,
        fx_cash=converted,
        fx_needed=fx_needed,
        fx_cost=fx_cost,
    )


def _fit_fixed(
    cfg: Config,
    targets: dict[str, float],
    marks: dict[str, float],
    values: dict[str, float],
    base: float,
    warnings: list[str],
) -> set[str]:
    """Turn fixed holdings into weights of `base` (what the targets are measured against)
    and fit the % targets into what they leave. Returns the symbols never to sell."""
    keep = {f.symbol for f in cfg.fixed if f.shares is not None}
    if not cfg.fixed or base <= 0:
        return keep
    fixed_syms = cfg.fixed_symbols
    footprint = 0.0
    for f in cfg.fixed:
        if f.shares is not None:
            mark = marks.get(f.symbol)
            if mark is None:
                continue
            want = f.shares * mark
            footprint += max(want, values.get(f.symbol, 0.0))  # extra shares are kept, not sold
        else:
            want = f.amount or 0.0
            footprint += want
        targets[f.symbol] = want / base
    pct_syms = [s for s, w in targets.items() if s not in fixed_syms and w > 0]
    pct_sum = sum(targets[s] for s in pct_syms)
    room = max(0.0, 1 - footprint / base)
    if footprint >= base:
        warnings.append("고정 종목이 투자할 수 있는 금액보다 커서, 다른 종목은 사지 않아요.")
    if pct_sum > 0 and abs(pct_sum - room) > 0.005:
        factor = room / pct_sum
        for s in pct_syms:
            targets[s] *= factor
        warnings.append(
            f"고정 종목이 지금 전체의 {footprint / base * 100:.1f}%예요. 다른 목표 합계 {pct_sum * 100:.1f}%를 "
            f"남은 {room * 100:.1f}%에 맞춰 비율대로 {'늘려서' if factor > 1 else '줄여서'} 계산했어요."
        )
    return keep


def _choose_mode(
    cfg: Config,
    current: dict[str, float],
    targets: dict[str, float],
    invested: float,
    today: date,
    last_rebalance_year: Optional[int],
    force_mode: Optional[str],
    keep: Optional[set[str]] = None,
) -> tuple[str, str]:
    r = cfg.rules
    if force_mode == REBALANCE:
        return REBALANCE, "직접 요청한 리밸런싱이에요."
    if invested < r.min_value_for_rebalance:
        return CONTRIBUTION, (
            f"투자 금액이 {r.min_value_for_rebalance:,.0f} 미만이라 매도 없이 모자란 종목부터 사요."
        )
    # Holdings that are never sold (fixed in shares) can't trigger a rebalance.
    drift_pp, sym = max((((current[s] - targets[s]) * 100, s) for s in targets if s not in (keep or set())), default=(0.0, ""))
    if drift_pp >= r.drift_threshold_pp:
        if targets[sym] == 0:
            return REBALANCE, (
                f"{sym}: 목표에서 뺐는데 {drift_pp:.1f}%p가 남아 있어요 (기준 {r.drift_threshold_pp:g}%p)."
            )
        return REBALANCE, f"{sym}: 목표보다 {drift_pp:.1f}%p 많아요 (기준 {r.drift_threshold_pp:g}%p)."
    if today.month == r.annual_rebalance_month and last_rebalance_year != today.year:
        return REBALANCE, f"{today.year}년 연간 리밸런싱이에요."
    return CONTRIBUTION, "정기 적립이에요. 모자란 종목부터 사요."


def _buy_orders(
    cfg: Config,
    targets: dict[str, float],
    marks: dict[str, float],
    values: dict[str, float],
    quotes: dict[str, Quote],
    total_for_targets: float,
    cash_available: float,
    max_orders: int,
    warnings: list[str],
    ticks: Optional[dict] = None,
) -> tuple[list[Order], float]:
    """Fill the largest shortfalls first, in whole shares, within the cash on hand."""
    r = cfg.rules
    ticks = ticks or {}
    fixed = {f.symbol: f for f in cfg.fixed}
    shortfalls = []
    for sym, weight in targets.items():
        if sym not in marks:
            continue
        gap = weight * total_for_targets - values.get(sym, 0.0)
        if gap >= r.min_order_value:
            shortfalls.append((gap, sym))
        elif sym in fixed:
            _warn_small_fixed(fixed[sym], gap, values.get(sym, 0.0) / marks[sym], r.min_order_value, warnings)
    shortfalls.sort(reverse=True)

    orders: list[Order] = []
    remaining = cash_available
    first_miss: Optional[str] = None
    for gap, sym in shortfalls:
        if len(orders) >= max_orders:
            break
        ref = quotes[sym].buy_reference
        if not ref:
            continue
        limit = round_to_tick(ref * (1 + r.limit_buffer_pct / 100), ticks.get(sym), up=True)
        cap = min(remaining, r.max_order_value)
        f = fixed.get(sym)
        if f is not None and f.shares is not None:
            # Count shares, not money: the limit's buffer must not cost the last share.
            missing = math.floor(f.shares - values.get(sym, 0.0) / marks[sym] + 1e-9)
            qty = min(missing, math.floor(cap / limit))
        else:
            qty = math.floor(min(gap, cap) / limit)
        fee = 0.0
        while qty > 0:  # the estimated commission comes out of the same cash
            fee = cfg.fees.estimate(qty * limit)
            if qty * limit + fee <= remaining + 1e-9:
                break
            qty -= 1
        if qty <= 0:
            why = _why_not_bought(sym, gap, limit, remaining, f is not None and f.amount is not None)
            if f is not None:
                warnings.append(why)
            elif first_miss is None:
                first_miss = why
            continue
        notional = qty * limit
        if notional < r.min_order_value:
            continue
        if gap > r.max_order_value and cap == r.max_order_value:
            warnings.append(f"{sym}: 1회 주문 한도 {r.max_order_value:,.0f}에 걸려서 일부만 사요.")
        orders.append(Order(sym, BUY, qty, limit, fee))
        remaining -= notional + fee
    if not orders and first_miss:
        warnings.append(first_miss)
    return orders, remaining


def _why_not_bought(sym: str, gap: float, limit: float, cash: float, fixed_amount: bool) -> str:
    if fixed_amount and limit > gap:
        return (
            f"{sym}: 1주 가격(약 {limit:,.2f})이 고정 금액까지 모자란 금액({gap:,.2f})보다 커서 살 수 없어요. "
            "금액을 1주 가격 이상으로 올리거나 주 수로 고정하세요."
        )
    if limit > gap:
        return f"{sym}: 1주 가격(약 {limit:,.2f})이 모자란 금액({gap:,.2f})보다 커서 이번에는 사지 않아요."
    return f"{sym}: 쓸 수 있는 현금({max(cash, 0.0):,.2f})이 1주 가격(약 {limit:,.2f})보다 적어서 이번에는 못 사요."


def _warn_small_fixed(f, gap: float, held: float, min_order: float, warnings: list[str]) -> None:
    """A fixed holding still short of its size, by less than the smallest order the app sends."""
    if f.shares is not None and f.shares - held >= 1 - 1e-9:
        warnings.append(
            f"{f.symbol}: 고정 수량까지 {math.floor(f.shares - held + 1e-9)}주가 모자라지만 "
            f"주문 금액({max(gap, 0.0):,.2f})이 최소 주문 금액({min_order:,.0f})보다 작아서 사지 않아요 (rules.min_order_value)."
        )
    elif f.amount is not None and held <= 0 and gap > 0:
        warnings.append(
            f"{f.symbol}: 고정 금액({f.amount:,.2f})이 최소 주문 금액({min_order:,.0f})보다 작아서 사지 않아요 (rules.min_order_value)."
        )


def _rebalance_orders(
    cfg: Config,
    snap: AccountSnapshot,
    targets: dict[str, float],
    marks: dict[str, float],
    values: dict[str, float],
    investable_total: float,
    warnings: list[str],
    keep: Optional[set[str]] = None,
) -> list[Order]:
    r = cfg.rules
    ticks = snap.tick_rules
    sells: list[Order] = []
    proceeds = 0.0
    for sym, weight in targets.items():
        if sym not in marks or sym in (keep or set()):
            continue
        excess = values.get(sym, 0.0) - weight * investable_total
        if excess < r.min_order_value:
            continue
        ref = snap.quotes[sym].sell_reference
        if not ref:
            continue
        held = math.floor(snap.positions.get(sym, 0))
        qty = min(math.floor(min(excess, r.max_order_value) / ref), held)
        if qty <= 0:
            continue
        if excess > r.max_order_value:
            warnings.append(f"{sym}: 1회 주문 한도 {r.max_order_value:,.0f}에 걸려서 일부만 팔아요.")
        limit = round_to_tick(ref * (1 - r.limit_buffer_pct / 100), ticks.get(sym), up=False)
        fee = cfg.fees.estimate(qty * limit)
        sells.append(Order(sym, SELL, qty, limit, fee))
        proceeds += qty * limit - fee

    post_values = dict(values)
    for o in sells:
        post_values[o.symbol] -= o.quantity * marks[o.symbol]
    cash_after = max(0.0, snap.cash - r.cash_reserve) + proceeds
    buys, _ = _buy_orders(
        cfg, targets, marks, post_values, snap.quotes, investable_total, cash_after, len(targets), warnings, ticks=ticks
    )
    return sells + buys


def _project(
    targets: dict[str, float],
    marks: dict[str, float],
    values: dict[str, float],
    cash: float,
    orders: list[Order],
) -> tuple[dict[str, float], float]:
    v = dict(values)
    c = cash
    for o in orders:
        moved = o.quantity * marks[o.symbol]
        if o.side == BUY:
            v[o.symbol] = v.get(o.symbol, 0.0) + moved
        else:
            v[o.symbol] = v.get(o.symbol, 0.0) - moved
        c += o.cash_effect
    total = sum(v.values()) + c
    return {s: v.get(s, 0.0) / total for s in targets}, c
