"""楚门核心独立纯规则基准库（ZHB-02，纯标准库 Decimal，零 LLM 成本，完全独立于旧 A）。

在冻结的共同交易约束（同一可交易池、同一截断时点、同一首可成交时点、同一费率与滑点口径、
零现金利息）下，确定性计算以下 5 条独立规则基准：
  - B01:             全现金
  - B03:             可交易池每 7 天再平衡等权
  - B04:             每 7 天选已收盘 7 日收益前 5 等权
  - B03_B04_50_50:   独立子账户初始各半投入 B03 与 B04，各自内部再平衡，按日净值相加计算真实组合回撤
  - B_RISK_MATCHED:  事前可执行无前视的波动率缩放风险匹配基准（仅使用 <= d 历史已实现波动率）
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
import json
import math
from pathlib import Path
import statistics as st
from typing import Any, Callable

from .broker import compute_orders

DAY_MS = 86_400_000
QTY_QUANT = Decimal('0.00000001')
STEP_QUANT = Decimal('0.000001')


@dataclass(frozen=True)
class BenchmarkConfig:
    """冻结的共同交易约束配置。"""
    init_cash: float = 1000.0
    fee: float = 0.001
    slippage_bps: float = 0.0
    fee_mult: float = 1.0
    rebalance_days: int = 7
    top_k: int = 5
    min_notional: float = 10.0
    step: float = 1e-6
    target_ann_vol: float = 0.25
    vol_lookback: int = 30
    cash_rate_daily: float = 0.0

    @property
    def eff_fee(self) -> float:
        return float(self.fee) * float(self.fee_mult)

    @property
    def eff_slippage_bps(self) -> float:
        return float(self.slippage_bps) * float(self.fee_mult)


def _date_of(day: int) -> str:
    return datetime.fromtimestamp(int(day) * 86400, timezone.utc).strftime('%Y-%m-%d')


def _floor_step_dec(qty: Decimal, step: Decimal = STEP_QUANT) -> Decimal:
    if qty <= 0:
        return Decimal('0')
    units = (qty / step).to_integral_value(rounding=ROUND_DOWN)
    q = (units * step).quantize(QTY_QUANT, rounding=ROUND_DOWN)
    return q if q > 0 else Decimal('0')


def _equal_weights(symbols: list[str], total_weight: float = 1.0) -> list[dict[str, Any]]:
    syms = sorted(set(symbols))
    if not syms or total_weight <= 1e-9:
        return []
    expo = max(0.0, min(1.0, float(total_weight)))
    w = math.floor(expo * 1_000_000 / len(syms)) / 1_000_000
    if w <= 0:
        return []
    return [dict(symbol=s, weight=w) for s in syms]


def _tradable_universe(closes: dict[str, dict[int, Any]], day: int) -> list[str]:
    """当日可交易池：要求 day 及 day-7 收盘价均存在且为正（严格与 simworld._universe_at 同口径）。"""
    out = []
    for sym in sorted(closes):
        c = closes[sym]
        p_now = c.get(day)
        p_prev = c.get(day - 7)
        if p_now is None or p_prev is None:
            continue
        if float(p_now) > 0 and float(p_prev) > 0:
            out.append(sym)
    return out


def _ret7d_map(closes: dict[str, dict[int, Any]], universe: list[str], day: int) -> dict[str, float]:
    out: dict[str, float] = {}
    for sym in universe:
        c = closes.get(sym) or {}
        if day in c and (day - 7) in c:
            p0, p1 = float(c[day - 7]), float(c[day])
            if p0 > 0 and p1 > 0:
                out[sym] = p1 / p0 - 1.0
    return out


def _realized_ew_ann_vol(closes: dict[str, dict[int, Any]], universe: list[str], day: int, lookback: int) -> float | None:
    """仅使用 <= day 的已收盘价格计算可交易池等权组合过去 lookback 日已实现年化波动率。"""
    if not universe or lookback < 2:
        return None
    port_rets: list[float] = []
    for back in range(lookback - 1, -1, -1):
        dd = day - back
        r_day: list[float] = []
        for sym in universe:
            c = closes.get(sym) or {}
            if dd in c and (dd - 1) in c:
                p0, p1 = float(c[dd - 1]), float(c[dd])
                if p0 > 0 and p1 > 0:
                    r_day.append(p1 / p0 - 1.0)
        if r_day:
            port_rets.append(sum(r_day) / len(r_day))
    if len(port_rets) < 5:
        return None
    vol_d = st.pstdev(port_rets)
    if vol_d <= 0:
        return 0.0
    return vol_d * math.sqrt(365.0)


def _compute_curve_metrics(
    init_cash: float,
    daily_rows: list[dict[str, Any]],
    *,
    fees_total: float,
    turnover_notional: float,
    fills_count: int,
) -> dict[str, Any]:
    nums = [float(r['equity']) for r in daily_rows] or [float(init_cash)]
    peak = float(init_cash)
    mdd = 0.0
    for eq in nums:
        if eq > peak:
            peak = eq
        if peak > 0:
            mdd = min(mdd, eq / peak - 1.0)
    rets = [nums[i + 1] / nums[i] - 1.0 for i in range(len(nums) - 1) if nums[i] > 0]
    sharpe = (
        round(st.mean(rets) / sd * math.sqrt(365.0), 4)
        if len(rets) > 2 and (sd := st.stdev(rets)) > 0
        else None
    )
    ann_vol = round(st.pstdev(rets) * math.sqrt(365.0) * 100.0, 2) if len(rets) >= 2 else 0.0
    avg_eq = (sum(nums) / len(nums)) if nums else float(init_cash)
    turnover_x = round(turnover_notional / avg_eq, 4) if avg_eq > 0 else 0.0
    return dict(
        init_cash=round(float(init_cash), 2),
        final_equity=round(nums[-1], 2),
        total_pct=round((nums[-1] / init_cash - 1.0) * 100.0, 2) if init_cash > 0 else 0.0,
        max_drawdown_pct=round(mdd * 100.0, 2),
        ann_vol_pct=ann_vol,
        sharpe=sharpe,
        fees_total=round(float(fees_total), 6),
        turnover_x=turnover_x,
        fills=int(fills_count),
    )


def _simulate_target_fn(
    name: str,
    closes: dict[str, dict[int, Any]],
    start_day: int,
    days: int,
    cfg: BenchmarkConfig,
    target_fn: Callable[[int, int, list[str]], list[dict[str, Any]] | None],
    *,
    init_cash_override: float | None = None,
) -> dict[str, Any]:
    """用与 simworld 完全一致的次日收盘成交 + Decimal 守恒账本运行单个独立规则策略。"""
    init_cash = float(cfg.init_cash if init_cash_override is None else init_cash_override)
    fee_d = Decimal(str(cfg.eff_fee))
    slip_rate_d = Decimal(str(cfg.eff_slippage_bps)) / Decimal('10000')
    step_d = Decimal(str(cfg.step))
    cash_rate_d = Decimal(str(cfg.cash_rate_daily))
    one_plus_fee_d = Decimal('1') + fee_d

    cash_d = Decimal(str(init_cash))
    pos_d: dict[str, Decimal] = {}
    last_known_px_d: dict[str, Decimal] = {}
    pending: list[dict[str, Any]] = []
    fees_total_d = Decimal('0')
    turnover_notional_d = Decimal('0')
    fills: list[dict[str, Any]] = []
    daily: list[dict[str, Any]] = []

    base_universe = sorted(closes)
    for i in range(days):
        d = start_day + i
        day_str = _date_of(d)
        if i > 0 and cash_rate_d != 0 and cash_d > 0:
            cash_d *= (Decimal('1') + cash_rate_d)

        tradable_px_d: dict[str, Decimal] = {}
        for s in set(base_universe) | set(pos_d):
            raw_px = closes.get(s, {}).get(d)
            if raw_px is not None:
                px_v = Decimal(str(raw_px))
                if px_v > 0:
                    tradable_px_d[s] = px_v
                    last_known_px_d[s] = px_v

        # 1) 结算到期挂单（排除停牌陈旧价；先卖后买）
        for ob in [x for x in pending if x['due_day'] == d]:
            carry: list[dict[str, Any]] = []
            sells = [o for o in ob['orders'] if o['side'] == 'sell']
            buys = [o for o in ob['orders'] if o['side'] != 'sell']

            for o in sells:
                sym = o['symbol']
                px_d = tradable_px_d.get(sym)
                if px_d is None or px_d <= 0:
                    carry.append(dict(o))
                    continue
                avail_d = pos_d.get(sym, Decimal('0'))
                actual_d = min(Decimal(str(o['qty'])), avail_d)
                if actual_d <= 0:
                    continue
                exec_px_d = px_d * (Decimal('1') - slip_rate_d)
                notional_d = actual_d * exec_px_d
                f_d = notional_d * fee_d
                cash_d += notional_d - f_d
                fees_total_d += f_d
                turnover_notional_d += notional_d
                rem_pos = (avail_d - actual_d).quantize(QTY_QUANT, rounding=ROUND_DOWN)
                if rem_pos <= Decimal('0.00000001'):
                    pos_d.pop(sym, None)
                else:
                    pos_d[sym] = rem_pos
                fills.append(dict(
                    day=d, date=day_str, symbol=sym, side='sell',
                    qty=float(actual_d), price=float(exec_px_d),
                    fee=round(float(f_d), 8), notional=round(float(notional_d), 6),
                ))

            tradable_buys = []
            for o in buys:
                sym = o['symbol']
                px_d = tradable_px_d.get(sym)
                if px_d is None or px_d <= 0:
                    carry.append(dict(o))
                    continue
                exec_px_d = px_d * (Decimal('1') + slip_rate_d)
                want_d = Decimal(str(o['qty']))
                if want_d > 0:
                    tradable_buys.append((sym, px_d, exec_px_d, want_d))

            total_cost_d = sum((wq * epx * one_plus_fee_d for _, _, epx, wq in tradable_buys), Decimal('0'))
            scale_d = (cash_d / total_cost_d) if (total_cost_d > cash_d > 0) else (Decimal('0') if cash_d <= 0 else Decimal('1'))
            for sym, _, exec_px_d, want_d in tradable_buys:
                actual_d = _floor_step_dec(want_d * scale_d, step_d)
                unit_cost_d = exec_px_d * one_plus_fee_d
                if actual_d * unit_cost_d > cash_d:
                    actual_d = _floor_step_dec(max(Decimal('0'), cash_d) / unit_cost_d, step_d)
                if actual_d <= 0:
                    continue
                notional_d = actual_d * exec_px_d
                f_d = notional_d * fee_d
                cash_d -= notional_d + f_d
                if cash_d < Decimal('0') and cash_d > Decimal('-1e-9'):
                    cash_d = Decimal('0')
                fees_total_d += f_d
                turnover_notional_d += notional_d
                pos_d[sym] = (pos_d.get(sym, Decimal('0')) + actual_d).quantize(QTY_QUANT, rounding=ROUND_DOWN)
                fills.append(dict(
                    day=d, date=day_str, symbol=sym, side='buy',
                    qty=float(actual_d), price=float(exec_px_d),
                    fee=round(float(f_d), 8), notional=round(float(notional_d), 6),
                ))

            pending.remove(ob)
            if carry:
                pending.append(dict(due_day=d + 1, orders=carry))

        # 2) 收盘估值（含持仓停牌最后价）
        val_prices_d: dict[str, Decimal] = {}
        for s in set(base_universe) | set(pos_d):
            if s in tradable_px_d:
                val_prices_d[s] = tradable_px_d[s]
            elif s in pos_d and s in last_known_px_d:
                val_prices_d[s] = last_known_px_d[s]
        pos_val_d = sum((q * val_prices_d.get(s, Decimal('0')) for s, q in pos_d.items()), Decimal('0'))
        equity_d = (cash_d + pos_val_d).quantize(Decimal('0.000001'))
        if cash_d < Decimal('-0.000001') or abs(equity_d - (cash_d + pos_val_d)) > Decimal('0.0001'):
            raise AssertionError(f'benchmark {name} conservation violated on day {d}')

        daily.append(dict(
            day=d, date=day_str, equity=float(equity_d),
            cash=float(cash_d.quantize(Decimal('0.000001'))),
            positions={s: float(q) for s, q in pos_d.items()},
        ))

        # 3) 当日收盘后产生目标组合，挂次日收盘成交
        uni_d = _tradable_universe(closes, d)
        tgt = target_fn(i, d, uni_d)
        if tgt is not None:
            acct_snap = dict(
                cash=float(cash_d),
                positions={s: float(q) for s, q in pos_d.items()},
                prices={s: float(v) for s, v in val_prices_d.items()},
                equity=float(equity_d),
            )
            ord_res = compute_orders(
                tgt, acct_snap,
                fee=cfg.eff_fee, step=cfg.step, min_notional=cfg.min_notional,
            )
            if not ord_res.get('errors'):
                pending.clear()
                if ord_res.get('orders'):
                    pending.append(dict(due_day=d + 1, orders=ord_res['orders']))

    summary = _compute_curve_metrics(
        init_cash, daily,
        fees_total=float(fees_total_d),
        turnover_notional=float(turnover_notional_d),
        fills_count=len(fills),
    )
    return dict(name=name, summary=summary, daily=daily, fills=fills,
                _fees_total_raw=float(fees_total_d), _turnover_notional_raw=float(turnover_notional_d))


def run_benchmarks(
    closes: dict[str, dict[int, Any]],
    start_day: int,
    days: int,
    *,
    universe: list[str] | None = None,
    config: BenchmarkConfig | None = None,
) -> dict[str, Any]:
    """运行全部核心独立纯规则基准，返回明细与对照汇总。"""
    cfg = config or BenchmarkConfig()
    if universe is not None:
        use_closes = {s: dict(closes[s]) for s in universe if s in closes}
    else:
        use_closes = {s: dict(v) for s, v in closes.items()}

    rebal = max(1, int(cfg.rebalance_days))
    top_k = max(1, int(cfg.top_k))

    def b01_target(i: int, d: int, uni: list[str]):
        return [] if i == 0 else None

    def b03_target(i: int, d: int, uni: list[str]):
        if i % rebal != 0:
            return None
        return _equal_weights(uni, 1.0)

    def b04_target(i: int, d: int, uni: list[str]):
        if i % rebal != 0:
            return None
        r7 = _ret7d_map(use_closes, uni, d)
        ranked = [s for s, _ in sorted(r7.items(), key=lambda kv: (-kv[1], kv[0]))[:top_k]]
        return _equal_weights(ranked, 1.0)

    def risk_matched_target(i: int, d: int, uni: list[str]):
        if i % rebal != 0:
            return None
        rv = _realized_ew_ann_vol(use_closes, uni, d, cfg.vol_lookback)
        if rv is None:
            expo = 0.5
        elif rv <= 1e-9:
            expo = 1.0
        else:
            expo = max(0.0, min(1.0, float(cfg.target_ann_vol) / rv))
        # B03 + B04 目标混合权重事前按波动率倒数缩放至目标年化波动率
        w_map: dict[str, float] = {}
        for t in _equal_weights(uni, 0.5 * expo):
            w_map[t['symbol']] = w_map.get(t['symbol'], 0.0) + t['weight']
        r7 = _ret7d_map(use_closes, uni, d)
        top_syms = [s for s, _ in sorted(r7.items(), key=lambda kv: (-kv[1], kv[0]))[:top_k]]
        for t in _equal_weights(top_syms, 0.5 * expo):
            w_map[t['symbol']] = w_map.get(t['symbol'], 0.0) + t['weight']
        # 统一向下截断至 6 位小数防权重和 > 1.0
        return [
            dict(symbol=s, weight=math.floor(w * 1_000_000) / 1_000_000)
            for s, w in sorted(w_map.items())
            if w >= 1e-6
        ]

    b01 = _simulate_target_fn('B01', use_closes, start_day, days, cfg, b01_target)
    b03 = _simulate_target_fn('B03', use_closes, start_day, days, cfg, b03_target)
    b04 = _simulate_target_fn('B04', use_closes, start_day, days, cfg, b04_target)

    # B03_B04_50_50：独立子账户初始各半，各自内部再平衡，按日净值相加计算真实组合净值与最大回撤
    half_cash = float(cfg.init_cash) / 2.0
    sub_b03 = _simulate_target_fn('B03_sub', use_closes, start_day, days, cfg, b03_target, init_cash_override=half_cash)
    sub_b04 = _simulate_target_fn('B04_sub', use_closes, start_day, days, cfg, b04_target, init_cash_override=half_cash)
    comb_daily: list[dict[str, Any]] = []
    for r1, r2 in zip(sub_b03['daily'], sub_b04['daily']):
        merged_pos: dict[str, float] = {}
        for s, q in r1['positions'].items():
            merged_pos[s] = merged_pos.get(s, 0.0) + float(q)
        for s, q in r2['positions'].items():
            merged_pos[s] = merged_pos.get(s, 0.0) + float(q)
        comb_daily.append(dict(
            day=r1['day'],
            date=r1['date'],
            equity=round(float(r1['equity']) + float(r2['equity']), 6),
            cash=round(float(r1['cash']) + float(r2['cash']), 6),
            sub_b03_equity=r1['equity'],
            sub_b04_equity=r2['equity'],
            positions=merged_pos,
        ))
    comb_fees = sub_b03['_fees_total_raw'] + sub_b04['_fees_total_raw']
    comb_turn = sub_b03['_turnover_notional_raw'] + sub_b04['_turnover_notional_raw']
    comb_fills = sub_b03['fills'] + sub_b04['fills']
    b03_b04 = dict(
        name='B03_B04_50_50',
        summary=_compute_curve_metrics(
            cfg.init_cash, comb_daily,
            fees_total=comb_fees,
            turnover_notional=comb_turn,
            fills_count=len(comb_fills),
        ),
        daily=comb_daily,
        fills=comb_fills,
        sub_accounts=dict(B03=sub_b03['summary'], B04=sub_b04['summary']),
    )

    b_rm = _simulate_target_fn('B_RISK_MATCHED', use_closes, start_day, days, cfg, risk_matched_target)

    # 移除内部核算字段
    for item in (b01, b03, b04, b_rm):
        item.pop('_fees_total_raw', None)
        item.pop('_turnover_notional_raw', None)

    ordered = [b01, b03, b04, b03_b04, b_rm]
    comparison = [dict(name=b['name'], **b['summary']) for b in ordered]
    return dict(
        config=dict(**asdict(cfg), eff_fee=cfg.eff_fee, eff_slippage_bps=cfg.eff_slippage_bps),
        start_day=int(start_day),
        days=int(days),
        benchmarks={b['name']: b for b in ordered},
        comparison=comparison,
    )


def load_closes_from_dir(data_dir: str | Path, universe: list[str] | None = None) -> dict[str, dict[int, str]]:
    """从指定数据目录（含 eval/klines-*.json）加载收盘价序列。"""
    eval_dir = Path(data_dir) / 'eval'
    if not eval_dir.exists():
        raise FileNotFoundError(f'未找到行情目录: {eval_dir}')
    out: dict[str, dict[int, str]] = {}
    if universe:
        paths = [(sym, eval_dir / f'klines-{sym}.json') for sym in universe]
    else:
        paths = [(p.stem.removeprefix('klines-'), p) for p in sorted(eval_dir.glob('klines-*.json'))]
    for sym, p in paths:
        if not p.exists():
            continue
        rows = json.loads(p.read_text(encoding='utf-8')).get('rows') or []
        out[sym] = {int(r[0]) // DAY_MS: str(r[4]) for r in rows}
    return out


def format_benchmark_table(result: dict[str, Any]) -> str:
    """将基准评测结果格式化为可读 ASCII 对照表。"""
    cfg = result.get('config') or {}
    lines = [
        f"Benchmarks | start_day={result.get('start_day')} days={result.get('days')} "
        f"init_cash={cfg.get('init_cash')} eff_fee={cfg.get('eff_fee')} "
        f"eff_slip_bps={cfg.get('eff_slippage_bps')} fee_mult={cfg.get('fee_mult')}",
        '-' * 96,
        f"{'NAME':16s} | {'FINAL':>10s} | {'RET%':>8s} | {'MDD%':>8s} | {'VOL%':>7s} | {'SHARPE':>7s} | {'FEES':>9s} | {'TURN':>6s} | {'FILLS':>5s}",
        '-' * 96,
    ]
    for row in result.get('comparison') or []:
        sh_str = f"{row['sharpe']:7.2f}" if row.get('sharpe') is not None else f"{'N/A':>7s}"
        lines.append(
            f"{row['name']:16s} | {row['final_equity']:10.2f} | {row['total_pct']:+7.2f}% | "
            f"{row['max_drawdown_pct']:+7.2f}% | {row['ann_vol_pct']:6.2f}% | {sh_str} | "
            f"{row['fees_total']:9.4f} | {row['turnover_x']:6.2f} | {row['fills']:5d}"
        )
    lines.append('-' * 96)
    return '\n'.join(lines)
