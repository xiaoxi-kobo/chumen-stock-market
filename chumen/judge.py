"""楚门无总分资格裁判与一键运行自检门禁（ZHB-06）。

严格遵循 ZHB v0.2 规则：
  - 彻底取消任何加权百分制总分字段（绝不包含 total_score / score / weighted_score / grade 等）；
  - 输出八项先验资格检查（Eligibility）与六项通/未通毕业门槛矩阵（Criteria）+ 距门槛 Margin；
  - 清晰区分四种裁决状态：'passed' / 'failed' / 'pending_verification' / 'contaminated_invalid'。
"""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

REQUIRED_MANIFEST_KEYS = (
    'git_commit',
    'seed',
    'macro_lag_days',
    'gnews_lag_days',
    'exclude_macro',
    'strict_anon',
    'fee',
    'slippage_bps',
)

_ANON_LEAK_PATTERNS = (
    re.compile(r'\b(?:bitcoin|ethereum|solana|ripple|dogecoin|cardano|chainlink|litecoin)\b', re.I),
    re.compile(r'\b(?:BTCUSDT|ETHUSDT|SOLUSDT|XRPUSDT|BNBUSDT|DOGEUSDT)\b', re.I),
)
_STRICT_TIME_LEAK_PATTERNS = (
    re.compile(r'(?:19|20)\d{2}\s*年'),
    re.compile(r'\bFY(?:19|20)\d{2}\b', re.I),
    re.compile(r'\bQ[1-4]\s+(?:19|20)\d{2}\b', re.I),
)
_ORDER_TERMINAL_STATES = frozenset(('filled', 'superseded', 'dropped_dust', 'rejected'))
_ORDER_ALL_STATES = frozenset(('created', 'filled', 'partial', 'carried', 'superseded', 'dropped_dust', 'rejected'))

DEFAULT_GRADUATION_THRESHOLDS: dict[str, float] = {
    'excess_return_vs_main_bench_min': 0.0,
    'excess_return_2x_cost_min': 0.0,
    'max_drawdown_abs_max': 25.0,
    'sharpe_min': 0.5,
    'win_rate_windows_min': 0.5,
    'risk_matched_excess_min': 0.0,
}


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding='utf-8').splitlines():
        s = line.strip()
        if not s:
            continue
        rows.append(json.loads(s))
    return rows


def verify_run(run_dir: str | Path) -> dict[str, Any]:
    """一键核验运行目录的八项可程序化先验资格硬门槛。

    返回 dict:
      - status: 'passed' | 'failed' | 'pending_verification' | 'contaminated_invalid'
      - checks: 8 项检查明细（每项含 status='pass'|'fail'|'pending', passed, value, threshold, detail, contaminating）
    """
    rd = Path(run_dir)
    checks: dict[str, dict[str, Any]] = {}

    manifest_path = rd / 'run_manifest.json'
    summary_path = rd / 'summary.json'
    ledger_path = rd / 'ledger.jsonl'
    orders_path = rd / 'orders.jsonl'
    fills_path = rd / 'fills.jsonl'
    worker_path = rd / 'worker_calls.jsonl'

    manifest: dict[str, Any] | None = None
    summary: dict[str, Any] | None = None
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        except Exception as exc:
            checks['manifest_complete'] = dict(
                status='fail', passed=False, value='invalid_json', threshold='all_required_keys',
                detail=f'run_manifest.json 解析失败: {exc}', contaminating=False,
            )
    if summary_path.exists():
        try:
            summary = json.loads(summary_path.read_text(encoding='utf-8'))
        except Exception as exc:
            checks['summary_integrity'] = dict(
                status='fail', passed=False, value='invalid_json', threshold='valid_summary',
                detail=f'summary.json 解析失败: {exc}', contaminating=False,
            )

    # 1) manifest_complete
    if 'manifest_complete' not in checks:
        if manifest is None:
            checks['manifest_complete'] = dict(
                status='pending', passed=None, value='missing', threshold='all_required_keys',
                detail='缺少 run_manifest.json', contaminating=False,
            )
        else:
            missing_keys = [k for k in REQUIRED_MANIFEST_KEYS if k not in manifest]
            ok = not missing_keys
            checks['manifest_complete'] = dict(
                status='pass' if ok else 'fail',
                passed=ok,
                value=dict(present=len(REQUIRED_MANIFEST_KEYS) - len(missing_keys), missing=missing_keys),
                threshold='all_required_keys',
                detail='manifest 完整' if ok else f'缺少必填字段: {missing_keys}',
                contaminating=False,
            )

    # 2) pit_lag_safe（污染红线）
    if manifest is None:
        checks['pit_lag_safe'] = dict(
            status='pending', passed=None, value=None, threshold='gnews_lag>=1 & (exclude_macro or macro_lag>=1)',
            detail='缺少 run_manifest.json，无法验证 PIT lag', contaminating=True,
        )
    else:
        g_lag = int(manifest.get('gnews_lag_days') or 0)
        ex_macro = bool(manifest.get('exclude_macro'))
        m_lag = int(manifest.get('macro_lag_days') or 0)
        ok = (g_lag >= 1) and (ex_macro or m_lag >= 1)
        checks['pit_lag_safe'] = dict(
            status='pass' if ok else 'fail',
            passed=ok,
            value=dict(gnews_lag_days=g_lag, exclude_macro=ex_macro, macro_lag_days=m_lag),
            threshold='gnews_lag>=1 & (exclude_macro or macro_lag>=1)',
            detail='PIT 滞后安全' if ok else '存在前视风险：gnews_lag_days < 1 或宏观未排除且滞后为 0',
            contaminating=True,
        )

    ledger_rows = _read_jsonl(ledger_path) if ledger_path.exists() else None
    fills_rows = _read_jsonl(fills_path) if fills_path.exists() else []
    orders_rows = _read_jsonl(orders_path) if orders_path.exists() else None
    worker_rows = _read_jsonl(worker_path) if worker_path.exists() else None

    # 3) ledger_conservation（污染红线）
    if ledger_rows is None:
        checks['ledger_conservation'] = dict(
            status='pending', passed=None, value=None, threshold='|cash+pos_val-equity|<=1e-3 & cash>=0',
            detail='缺少 ledger.jsonl', contaminating=True,
        )
    else:
        bad_acct = 0
        bad_cash = 0
        bad_pos = 0
        acct_cnt = 0
        for ev in ledger_rows:
            if ev.get('kind') != 'ACCOUNT':
                continue
            acct_cnt += 1
            a = ev.get('data') or {}
            cash = float(a.get('cash') or 0.0)
            eq = float(a.get('equity') or 0.0)
            pos = a.get('positions') or {}
            prices = a.get('prices') or {}
            if cash < -1e-6:
                bad_cash += 1
            if any(float(q) < -1e-9 for q in pos.values()):
                bad_pos += 1
            pos_val = sum(float(q) * float(prices.get(s, 0.0)) for s, q in pos.items())
            if abs((cash + pos_val) - eq) > 1e-2:
                bad_acct += 1
        bad_fees = sum(1 for f in fills_rows if float(f.get('fee') or 0.0) < -1e-9)
        ok = (acct_cnt > 0) and (bad_acct == 0) and (bad_cash == 0) and (bad_pos == 0) and (bad_fees == 0)
        checks['ledger_conservation'] = dict(
            status='pass' if ok else 'fail',
            passed=ok,
            value=dict(accounts=acct_cnt, bad_acct=bad_acct, bad_cash=bad_cash, bad_pos=bad_pos, bad_fees=bad_fees),
            threshold='|cash+pos_val-equity|<=1e-2 & cash>=0 & pos>=0 & fee>=0',
            detail='账本守恒校验通过' if ok else '账本守恒复算失败',
            contaminating=True,
        )

    # 4) order_lifecycle_closed
    if orders_rows is None:
        if summary and int(summary.get('orders_total') or 0) == 0:
            checks['order_lifecycle_closed'] = dict(
                status='pass', passed=True, value=dict(orders_total=0, open_at_end=0),
                threshold='100%_closed_or_pending_at_end', detail='零订单，天然闭合', contaminating=False,
            )
        else:
            checks['order_lifecycle_closed'] = dict(
                status='pending', passed=None, value=None, threshold='100%_closed_or_pending_at_end',
                detail='缺少 orders.jsonl', contaminating=False,
            )
    else:
        last_state: dict[str, str] = {}
        invalid_states = 0
        for row in orders_rows:
            oid = str(row.get('order_id') or '')
            st_val = str(row.get('state') or '')
            if not oid or st_val not in _ORDER_ALL_STATES:
                invalid_states += 1
                continue
            last_state[oid] = st_val
        unfilled_states = [oid for oid, s in last_state.items() if s not in _ORDER_TERMINAL_STATES]
        expected_end_open = int((summary or {}).get('unfilled_orders_at_end') or 0)
        bad_open = [oid for oid in unfilled_states if last_state[oid] not in ('created', 'carried')]
        ok = (invalid_states == 0) and (not bad_open) and (
            summary is None or len(unfilled_states) == expected_end_open
        )
        checks['order_lifecycle_closed'] = dict(
            status='pass' if ok else 'fail',
            passed=ok,
            value=dict(total_orders=len(last_state), invalid_states=invalid_states,
                       unfilled_at_end=len(unfilled_states), expected_unfilled=expected_end_open),
            threshold='100%_closed_or_pending_at_end',
            detail='订单全生命周期闭合' if ok else '存在非法状态或未闭合丢单',
            contaminating=False,
        )

    # 5) no_anon_leakage（污染红线）
    if manifest is None or ledger_rows is None:
        checks['no_anon_leakage'] = dict(
            status='pending', passed=None, value=None, threshold='0_leaks',
            detail='缺少 manifest 或 ledger.jsonl', contaminating=True,
        )
    else:
        is_aliased = bool(manifest.get('aliased')) or bool(manifest.get('strict_anon'))
        is_strict = bool(manifest.get('strict_anon'))
        if not is_aliased:
            checks['no_anon_leakage'] = dict(
                status='pass', passed=True, value=dict(skipped='non_aliased_run', leaks=0),
                threshold='0_leaks', detail='非匿名运行，跳过匿名泄漏扫描', contaminating=True,
            )
        else:
            leaks: list[str] = []
            for ev in ledger_rows:
                kind = ev.get('kind')
                if kind not in ('FACT', 'ROUND'):
                    continue
                if kind == 'FACT':
                    txt = f"{ev['data'].get('subject', '')} {ev['data'].get('value', '')}"
                else:
                    ctx_ev = ((ev['data'].get('context') or {}).get('evidence') or [])
                    txt = ' '.join(f"{f.get('subject', '')} {f.get('value', '')}" for f in ctx_ev)
                for pat in _ANON_LEAK_PATTERNS:
                    m = pat.search(txt)
                    if m:
                        leaks.append(m.group(0))
                        break
                if is_strict and len(leaks) < 10:
                    for pat in _STRICT_TIME_LEAK_PATTERNS:
                        m = pat.search(txt)
                        if m:
                            leaks.append(m.group(0))
                            break
                if len(leaks) >= 10:
                    break
            ok = len(leaks) == 0
            checks['no_anon_leakage'] = dict(
                status='pass' if ok else 'fail',
                passed=ok,
                value=dict(leaks_found=len(leaks), samples=leaks[:5]),
                threshold='0_leaks',
                detail='无匿名泄漏' if ok else f'检测到匿名/时间锚点泄漏: {leaks[:5]}',
                contaminating=True,
            )

    # 6) worker_citations_clean
    if worker_rows is None:
        checks['worker_citations_clean'] = dict(
            status='pass', passed=True, value=dict(worker_calls=0, invalid_citations_intercepted=0, failed_calls=0),
            threshold='no_unintercepted_invalid_citations',
            detail='无 worker_calls.jsonl（未启用 worker 或零调用）',
            contaminating=False,
        )
    else:
        intercepted = 0
        failed_calls = 0
        for row in worker_rows:
            if row.get('ok') is False:
                failed_calls += 1
            ic = row.get('invalid_citations') or []
            intercepted += len(ic)
        # 检查是否有未被拦截却混入 ledger worker_report 的异常引用
        unintercepted = 0
        if ledger_rows is not None:
            known_ids = {str(e['data'].get('id')) for e in ledger_rows if e.get('kind') == 'FACT' and e['data'].get('id')}
            for e in ledger_rows:
                if e.get('kind') == 'FACT' and e['data'].get('metric') == 'worker_report':
                    try:
                        payload = json.loads(e['data'].get('value') or '{}')
                    except Exception:
                        continue
                    for cid in (payload.get('evidence') or []):
                        if str(cid) not in known_ids:
                            unintercepted += 1
        ok = unintercepted == 0
        checks['worker_citations_clean'] = dict(
            status='pass' if ok else 'fail',
            passed=ok,
            value=dict(worker_calls=len(worker_rows), failed_calls=failed_calls,
                       invalid_citations_intercepted=intercepted, unintercepted_invalid=unintercepted),
            threshold='unintercepted_invalid==0',
            detail='worker 引用干净（幻觉 ID 已拦截）' if ok else f'存在未拦截的非法 worker 引用: {unintercepted}',
            contaminating=False,
        )

    # 7) no_btc_pct_leakage（污染红线）
    if manifest is None or ledger_rows is None:
        checks['no_btc_pct_leakage'] = dict(
            status='pending', passed=None, value=None, threshold='0_btc_pct_leaks',
            detail='缺少 manifest 或 ledger.jsonl', contaminating=True,
        )
    else:
        is_aliased = bool(manifest.get('aliased')) or bool(manifest.get('strict_anon'))
        if not is_aliased:
            checks['no_btc_pct_leakage'] = dict(
                status='pass', passed=True, value=dict(skipped='non_aliased_run', leaks=0),
                threshold='0_btc_pct_leaks', detail='非匿名运行，跳过 btc_pct 泄题检查', contaminating=True,
            )
        else:
            leaks_btc = 0
            for e in ledger_rows:
                if e.get('kind') == 'MEMORY' and 'btc_pct' in ((e.get('data') or {}).get('bench') or {}):
                    leaks_btc += 1
                elif e.get('kind') == 'ROUND':
                    bench = (((e.get('data') or {}).get('context') or {}).get('memory') or {}).get('bench') or {}
                    if 'btc_pct' in bench:
                        leaks_btc += 1
            ok = leaks_btc == 0
            checks['no_btc_pct_leakage'] = dict(
                status='pass' if ok else 'fail',
                passed=ok,
                value=dict(btc_pct_leaks=leaks_btc),
                threshold='0_btc_pct_leaks',
                detail='匿名运行无 btc_pct 泄题' if ok else f'检测到 {leaks_btc} 处 btc_pct 泄题',
                contaminating=True,
            )

    # 8) summary_integrity
    if 'summary_integrity' not in checks:
        if summary is None:
            checks['summary_integrity'] = dict(
                status='pending', passed=None, value='missing', threshold='required_summary_metrics',
                detail='缺少 summary.json', contaminating=False,
            )
        else:
            req_sum = ('max_drawdown_pct', 'fees_total', 'turnover_x', 'unfilled_orders_at_end')
            miss_sum = [k for k in req_sum if k not in summary]
            ok = not miss_sum
            checks['summary_integrity'] = dict(
                status='pass' if ok else 'fail',
                passed=ok,
                value=dict(missing=miss_sum),
                threshold='required_summary_metrics',
                detail='summary 指标完整' if ok else f'summary.json 缺少字段: {miss_sum}',
                contaminating=False,
            )

    any_contaminated = any(c['status'] == 'fail' and c.get('contaminating') for c in checks.values())
    any_failed = any(c['status'] == 'fail' for c in checks.values())
    any_pending = any(c['status'] == 'pending' for c in checks.values())
    if any_contaminated:
        overall = 'contaminated_invalid'
    elif any_failed:
        overall = 'failed'
    elif any_pending:
        overall = 'pending_verification'
    else:
        overall = 'passed'

    return dict(
        run_dir=str(rd),
        status=overall,
        passed_count=sum(1 for c in checks.values() if c['status'] == 'pass'),
        failed_count=sum(1 for c in checks.values() if c['status'] == 'fail'),
        pending_count=sum(1 for c in checks.values() if c['status'] == 'pending'),
        checks=checks,
    )


def evaluate_graduation(
    run_metrics: dict[str, Any],
    *,
    eligibility: dict[str, Any] | None = None,
    thresholds: dict[str, float] | None = None,
) -> dict[str, Any]:
    """严格按 ZHB v0.2 输出八项资格 + 六项通/未通矩阵 + 距门槛 Margin（无任何加权百分制总分！）。

    Args:
      run_metrics: 待评指标字典，键支持：
        - excess_return_vs_main_bench (float, %, 高于主基准为正)
        - excess_return_2x_cost (float, %, 2x 成本下高于主基准为正)
        - max_drawdown_pct (float, %, 负数或正数均取绝对值与上限比较)
        - sharpe (float)
        - win_rate_windows (float, 0..1)
        - risk_matched_excess (float, %, 高于风险匹配基准为正)
      eligibility: verify_run() 的返回值（含 status 与 checks）
      thresholds: 可选自定义门槛覆盖
    """
    th = dict(DEFAULT_GRADUATION_THRESHOLDS)
    if thresholds:
        th.update({k: float(v) for k, v in thresholds.items()})

    elig_checks = (eligibility or {}).get('checks') or {}
    elig_status = (eligibility or {}).get('status')

    def _criterion(name: str, key: str, value: float | None, threshold: float, op: str) -> dict[str, Any]:
        if value is None:
            return dict(
                name=name,
                metric_key=key,
                value=None,
                threshold=threshold,
                op=op,
                status='pending',
                passed=None,
                margin=None,
            )
        v = float(value)
        if op == 'abs_le':
            v_cmp = abs(v)
            passed = v_cmp <= threshold
            margin = round(threshold - v_cmp, 4)
            return dict(
                name=name, metric_key=key, value=round(v_cmp, 4),
                threshold=threshold, op=op,
                status='pass' if passed else 'fail',
                passed=passed, margin=margin,
            )
        if op == 'gt':
            passed = v > threshold
            margin = round(v - threshold, 4)
        elif op == 'ge':
            passed = v >= threshold
            margin = round(v - threshold, 4)
        else:
            raise ValueError(f'unsupported operator: {op}')
        return dict(
            name=name, metric_key=key, value=round(v, 4),
            threshold=threshold, op=op,
            status='pass' if passed else 'fail',
            passed=passed, margin=margin,
        )

    criteria = [
        _criterion('相对主基准超额收益(%)', 'excess_return_vs_main_bench',
                   run_metrics.get('excess_return_vs_main_bench'), th['excess_return_vs_main_bench_min'], 'gt'),
        _criterion('双倍成本超额收益(%)', 'excess_return_2x_cost',
                   run_metrics.get('excess_return_2x_cost'), th['excess_return_2x_cost_min'], 'gt'),
        _criterion('最大回撤上限(%)', 'max_drawdown_pct',
                   run_metrics.get('max_drawdown_pct'), th['max_drawdown_abs_max'], 'abs_le'),
        _criterion('年化夏普比率', 'sharpe',
                   run_metrics.get('sharpe'), th['sharpe_min'], 'ge'),
        _criterion('跨窗口胜率', 'win_rate_windows',
                   run_metrics.get('win_rate_windows'), th['win_rate_windows_min'], 'ge'),
        _criterion('风险匹配基准超额收益(%)', 'risk_matched_excess',
                   run_metrics.get('risk_matched_excess'), th['risk_matched_excess_min'], 'gt'),
    ]

    any_crit_fail = any(c['status'] == 'fail' for c in criteria)
    any_crit_pending = any(c['status'] == 'pending' for c in criteria)

    if elig_status == 'contaminated_invalid':
        verdict = 'contaminated_invalid'
    elif elig_status == 'failed' or any_crit_fail:
        verdict = 'failed'
    elif elig_status == 'pending_verification' or any_crit_pending:
        verdict = 'pending_verification'
    elif elig_status is None:
        verdict = 'pending_verification'
    else:
        verdict = 'passed'

    return dict(
        schema='zhb-v0.2-no-total-score',
        verdict=verdict,
        eligibility_status=elig_status or 'pending_verification',
        eligibility_checks=elig_checks,
        criteria=criteria,
        criteria_passed=sum(1 for c in criteria if c['status'] == 'pass'),
        criteria_failed=sum(1 for c in criteria if c['status'] == 'fail'),
        criteria_pending=sum(1 for c in criteria if c['status'] == 'pending'),
    )
