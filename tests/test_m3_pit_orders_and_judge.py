"""M3 核心验证测试：PIT 防前视因果不变性、订单终态闭合、Decimal 守恒、防幻觉门禁、规则基准库与无总分裁判。"""
from __future__ import annotations

import asyncio
from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from chumen import (
    BenchmarkConfig,
    Decision,
    MACRO_DEFAULT_LAGS,
    REQUIRED_MANIFEST_KEYS,
    Target,
    Ticket,
    WorldData,
    evaluate_graduation,
    normalize_strict_series,
    run_benchmarks,
    run_standalone,
    run_world,
    synthetic_news,
    verify_run,
)
from chumen.cli import main as cli_main
from chumen.worlddata import _is_gnews_pt_row

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / 'scripts'
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _day_str(d: int) -> str:
    return datetime.fromtimestamp(d * 86400, timezone.utc).strftime('%Y-%m-%d')


def _make_closes(symbols, start_day, n_days, base=100.0, slope=0.5):
    return {
        s: {start_day + i: f'{base + idx * 10 + i * slope:.4f}' for i in range(n_days)}
        for idx, s in enumerate(symbols)
    }


class PitAndCausalInvarianceTests(unittest.TestCase):
    def test_default_worlddata_pit_lags_and_gnews_prefix_matching(self):
        d0 = 20100
        macro = {
            'SP500': {str(d0): 5000.0},
            'NASDAQCOM': {str(d0): 18000.0},
            'VIXCLS': {str(d0): 15.0},
            'DGS10': {str(d0): 4.2},
            'DCOILWTICO': {str(d0): 70.0},
            'DTWEXBGS': {str(d0): 120.0},
        }
        # 默认 exclude_macro=True，gnews_lag_days=1
        news = [
            dict(date=_day_str(d0), title='AAAUSDT headline kw', query='kw:crypto'),
            dict(date=_day_str(d0), title='AAAUSDT headline name', query='name:bitcoin'),
            dict(date=_day_str(d0), title='AAAUSDT headline macro', query='macro:fed'),
        ]
        self.assertTrue(_is_gnews_pt_row(news[0]))
        self.assertTrue(_is_gnews_pt_row(news[1]))
        self.assertTrue(_is_gnews_pt_row(news[2]))
        self.assertTrue(_is_gnews_pt_row(dict(query='name')))
        self.assertTrue(_is_gnews_pt_row(dict(query='macro')))
        self.assertFalse(_is_gnews_pt_row(dict(source='synthetic', query='kw:x')))

        w_default = WorldData({'AAAUSDT': {d0: '100', d0 + 1: '101'}}, ['AAAUSDT'], news_rows=news, macro=macro, qvol={})
        self.assertTrue(w_default.exclude_macro)
        self.assertEqual(w_default.gnews_lag_days, 1)
        f_d0 = w_default.facts(d0, (d0 + 1) * 24)
        self.assertFalse(any(f['metric'].startswith('macro_') and f['metric'] != 'macro_news' for f in f_d0))
        self.assertFalse(any(f['metric'] == 'news' for f in f_d0))
        f_d1 = w_default.facts(d0 + 1, (d0 + 2) * 24)
        self.assertEqual(sum(1 for f in f_d1 if f['metric'] == 'news'), 3)

        # 显式启用宏观：验证按 MACRO_DEFAULT_LAGS 逐序列延迟可见
        w_macro = WorldData({}, [], macro=macro, qvol={}, exclude_macro=False)
        for series, lag in MACRO_DEFAULT_LAGS.items():
            f_before = w_macro.facts(d0 + lag - 1, (d0 + lag) * 24)
            f_at = w_macro.facts(d0 + lag, (d0 + lag + 1) * 24)
            self.assertFalse(any(f['metric'] == f'macro_{series}' for f in f_before), f'{series} lag={lag} 前视泄露')
            self.assertTrue(any(f['metric'] == f'macro_{series}' for f in f_at), f'{series} lag={lag} 未按期可见')

    def test_normalize_strict_series_future_tampering_invariant(self):
        d0 = 20200
        closes_a = {
            'AAAUSDT': {d: str(100.0 + (d - d0)) for d in range(d0 - 10, d0 + 10)},
            'BBBUSDT': {d: str(50.0 + (d - d0) * 0.5) for d in range(d0 - 10, d0 + 10)},
        }
        qvol_a = {
            'AAAUSDT': {d: 1e6 + (d - (d0 - 10)) * 1e4 for d in range(d0 - 10, d0 + 10)},
            'BBBUSDT': {d: 2e6 + (d - (d0 - 10)) * 2e4 for d in range(d0 - 10, d0 + 10)},
        }
        closes_b = {s: dict(v) for s, v in closes_a.items()}
        qvol_b = {s: dict(v) for s, v in qvol_a.items()}
        # 恶意大幅篡改 d0 之后的未来收盘价与成交额
        for d in range(d0 + 1, d0 + 10):
            closes_b['AAAUSDT'][d] = '9999999.0'
            qvol_b['AAAUSDT'][d] = 999e9
            qvol_b['BBBUSDT'][d] = 1e12

        ca, qa = normalize_strict_series(closes_a, qvol_a, seed=7, start_day=d0)
        cb, qb = normalize_strict_series(closes_b, qvol_b, seed=7, start_day=d0)
        for s in ('AAAUSDT', 'BBBUSDT'):
            past_ca = {d: ca[s][d] for d in range(d0 - 10, d0 + 1)}
            past_cb = {d: cb[s][d] for d in range(d0 - 10, d0 + 1)}
            past_qa = {d: qa[s][d] for d in range(d0 - 10, d0 + 1)}
            past_qb = {d: qb[s][d] for d in range(d0 - 10, d0 + 1)}
            self.assertEqual(json.dumps(past_ca, sort_keys=True), json.dumps(past_cb, sort_keys=True))
            self.assertEqual(json.dumps(past_qa, sort_keys=True), json.dumps(past_qb, sort_keys=True))

    def test_synthetic_news_causal_and_order_invariant(self):
        d0 = 20200
        paths_a = [
            dict(symbol='AAAUSDT', from_day=d0, levels=[1.0, 1.10, 1.60, 0.50]),
            dict(symbol='BBBUSDT', from_day=d0, levels=[1.0, 1.00, 1.50, 1.50]),
        ]
        # 篡改第 3 天（idx=3）未来路径为暴涨
        paths_b = [
            dict(symbol='AAAUSDT', from_day=d0, levels=[1.0, 1.10, 1.60, 9.99]),
            dict(symbol='BBBUSDT', from_day=d0, levels=[1.0, 1.00, 1.50, 0.01]),
        ]
        cutoff_str = _day_str(d0 + 2)
        na = [r for r in synthetic_news(paths_a, seed=42) if r['date'] <= cutoff_str]
        nb = [r for r in synthetic_news(paths_b, seed=42) if r['date'] <= cutoff_str]
        # day=d0 (lvl 1.0 -> 1.0) 不得剧透任何新闻
        self.assertFalse(any(r['date'] == _day_str(d0) for r in na))
        # 未来 levels 改动不得影响 <= cutoff 的合成新闻（逐字节一致）
        self.assertEqual(json.dumps(na, sort_keys=True), json.dumps(nb, sort_keys=True))
        # 币种输入顺序反转必须产出完全逐字节一致的结果
        n_rev = [r for r in synthetic_news(list(reversed(paths_a)), seed=42) if r['date'] <= cutoff_str]
        self.assertEqual(json.dumps(na, sort_keys=True), json.dumps(n_rev, sort_keys=True))


class OrderLifecycleDecimalAndWorkerTests(unittest.TestCase):
    def test_order_lifecycle_superseded_carried_partial_and_decimal_conservation(self):
        d0 = 20200
        # HALTUSDT 在 d0+1 停牌（无当日价）-> d0 挂出的买单在 d0+1 顺延 carried；
        # d0+1 当日发布新计划（只买 ACTIVEUSDT）-> 旧挂单被逐笔写 superseded；
        closes = {
            'ACTIVEUSDT': {d: '100.0' for d in range(d0 - 15, d0 + 10)},
            'HALTUSDT': {d: '100.0' for d in range(d0 - 15, d0 + 10) if d != d0 + 1},
        }
        step = {'i': 0}

        async def planner(ctx):
            step['i'] += 1
            if step['i'] == 1:
                return Decision('publish', 'buy halt', target=[Target('HALTUSDT', 0.5)], why_better='t1')
            if step['i'] == 2:
                # 停牌挂单仍在 pending，此时发布新目标覆盖它 -> 触发 superseded
                return Decision('publish', 'switch active', target=[Target('ACTIVEUSDT', 0.8)], why_better='t2')
            if step['i'] == 3:
                return Decision('wait', 'hold')
            return Decision('publish', 'clear', target=[], why_better='exit')

        with tempfile.TemporaryDirectory() as tmp:
            out = asyncio.run(run_world(
                closes, d0, 6, planner=planner, init_cash=1000.0,
                fill_ratio=0.5, fee=0.002, slippage_bps=10.0, seed=123, log_dir=tmp,
            ))
            states = {e['state'] for e in out['orders']}
            self.assertIn('created', states)
            self.assertIn('carried', states)
            self.assertIn('superseded', states)
            self.assertIn('partial', states)
            self.assertTrue(out['summary']['ledger_conservation_ok'])
            self.assertTrue(out['summary']['order_lifecycle_closed'])
            self.assertGreater(out['summary']['fees_total'], 0.0)
            self.assertGreater(out['summary']['turnover_x'], 0.0)
            # 验证滑点生效：买价高于 100，卖价低于 100
            buy_fills = [f for f in out['fills'] if f['side'] == 'buy']
            sell_fills = [f for f in out['fills'] if f['side'] == 'sell']
            self.assertTrue(all(f['price'] > 100.0 for f in buy_fills))
            self.assertTrue(all(f['price'] < 100.0 for f in sell_fills))
            # 验证 run_manifest.json 完整性与 verify_run 通过
            manifest = json.loads((Path(tmp) / 'run_manifest.json').read_text(encoding='utf-8'))
            for k in REQUIRED_MANIFEST_KEYS:
                self.assertIn(k, manifest)
            self.assertEqual(manifest['seed'], 123)
            self.assertEqual(manifest['fee'], 0.002)
            self.assertEqual(manifest['slippage_bps'], 10.0)
            vr = verify_run(tmp)
            self.assertEqual(vr['status'], 'passed', vr)

    def test_buy_scale_shortfall_and_dropped_dust_recorded(self):
        d0 = 20200
        # d0+1 价格飙升 3 倍导致昨日挂单 buy_scale < 1，差额必须显式落盘 dropped_dust/partial
        closes = {
            'AAAUSDT': {d: ('300.0' if d >= d0 + 1 else '100.0') for d in range(d0 - 15, d0 + 5)},
        }
        step = {'i': 0}

        async def planner(ctx):
            step['i'] += 1
            if step['i'] == 1:
                return Decision('publish', 'all in', target=[Target('AAAUSDT', 0.99)], why_better='buy')
            return Decision('wait', 'hold')

        out = asyncio.run(run_world(closes, d0, 3, planner=planner, init_cash=1000.0, fee=0.001))
        states = [e['state'] for e in out['orders']]
        self.assertIn('partial', states)
        self.assertIn('dropped_dust', states)
        self.assertTrue(out['summary']['order_lifecycle_closed'])
        self.assertTrue(out['summary']['ledger_conservation_ok'])

    def test_worker_hallucination_intercepted_and_failure_logged(self):
        d0 = 20200
        closes = _make_closes(['AAAUSDT', 'BBBUSDT'], d0 - 15, 25)
        w = WorldData(closes, ['AAAUSDT', 'BBBUSDT'], qvol={})
        valid_id = f'ret7d:AAAUSDT:{_day_str(d0 + 1)}'

        def bad_cite_worker(tools):
            class FakeAgent:
                async def run(self, msg):
                    return SimpleNamespace(
                        usage=lambda: dict(input_tokens=100, output_tokens=20),
                        output=SimpleNamespace(model_dump=lambda: dict(
                            answer='ok', confidence='高', findings=['f1'],
                            evidence=[valid_id, 'HALLUCINATED_ID_999'], caveats='',
                        )),
                    )
            return FakeAgent()

        async def planner(ctx):
            if not ctx['jobs']:
                return Decision('work', 'check', add=[Ticket('t_bad_cite', 'disclosure', 'AAAUSDT', 'q', 'a')])
            return Decision('wait', 'hold')

        with tempfile.TemporaryDirectory() as tmp:
            out = asyncio.run(run_world(closes, d0, 2, world=w, planner=planner, worker=bad_cite_worker, log_dir=tmp))
            self.assertEqual(out['summary']['invalid_citations_total'], 1)
            wc_rows = [json.loads(l) for l in (Path(tmp) / 'worker_calls.jsonl').read_text(encoding='utf-8').splitlines()]
            self.assertEqual(wc_rows[0]['invalid_citations'], ['HALLUCINATED_ID_999'])
            self.assertEqual(wc_rows[0]['answer']['evidence'], [valid_id])
            self.assertEqual(wc_rows[0]['usage']['input_tokens'], 100)
            # verify_run 确认幻觉已被拦截（无未拦截泄漏混入 worker_report）
            self.assertEqual(verify_run(tmp)['status'], 'passed')

        def failing_worker(tools):
            class BoomAgent:
                async def run(self, msg):
                    raise TimeoutError('worker timed out')
            return BoomAgent()

        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(run_world(closes, d0, 2, world=w, planner=planner, worker=failing_worker, log_dir=tmp))
            wc_rows = [json.loads(l) for l in (Path(tmp) / 'worker_calls.jsonl').read_text(encoding='utf-8').splitlines()]
            self.assertFalse(wc_rows[0]['ok'])
            self.assertEqual(wc_rows[0]['error_type'], 'TimeoutError')

    def test_r5_scripts_no_btc_pct_empty_target_and_unified_neutralize(self):
        import r5_fix  # noqa: E402
        d0 = 20200
        closes = {'4ERFUSDT': {d0: '100', d0 + 1: '120'}, 'OTHERUSDT': {d0: '50', d0 + 1: '55'}}
        mem = r5_fix.build_memory(
            day=d0 + 1, date=_day_str(d0 + 1), equity=1050.0, cash=500.0, positions={},
            prices={'4ERFUSDT': 120.0, 'OTHERUSDT': 55.0}, daily_log=[], decisions_log=[],
            fills_log=[], init_cash=1000.0, start_day=d0, closes=closes, news_archive=[],
        )
        self.assertNotIn('btc_pct', mem['bench'])

        p2_src = (SCRIPTS / 'r5_fix_phase2.py').read_text(encoding='utf-8')
        self.assertIn('if target is not None:', p2_src)
        r5e_src = (SCRIPTS / 'r5_experiment.py').read_text(encoding='utf-8')
        self.assertIn('_r5_fix.neutralize_context', r5e_src)

        # 验证 ablation_report 在停牌日（stale_prices）不按陈旧价伪成交
        import ablation_report as ab  # noqa: E402
        acct = {
            d0: dict(cash=1000.0, positions={}, prices={'A': 10.0}, tradable_prices={'A': 10.0},
                     stale_prices=[], equity=1000.0, as_of=(d0 + 1) * 24),
            d0 + 1: dict(cash=1000.0, positions={}, prices={'A': 10.0}, tradable_prices={},
                         stale_prices=['A'], equity=1000.0, as_of=(d0 + 2) * 24),
        }
        res_halt = ab.replay('ai', ['A'], acct, [], {d0: [dict(symbol='A', weight=0.5)]}, 1000.0)
        self.assertEqual(res_halt['trades'], 0)


class BenchmarksAndJudgeTests(unittest.TestCase):
    def test_pure_rule_benchmarks_subaccounts_no_lookahead_and_fee_mult(self):
        d0 = 20200
        n_days = 40
        closes = {}
        for idx, sym in enumerate(('AAAUSDT', 'BBBUSDT', 'CCCUSDT', 'DDDUSDT', 'EEEUSDT', 'FFFUSDT')):
            series = {}
            px = 100.0
            for i in range(-35, n_days + 5):
                # 构造不同方向的波动曲线
                r = (0.03 if (i + idx) % 3 == 0 else -0.025) + (0.004 if idx < 3 else -0.002)
                px = max(1.0, px * (1.0 + r))
                series[d0 + i] = f'{px:.4f}'
            closes[sym] = series

        res_1x = run_benchmarks(closes, d0, 30, config=BenchmarkConfig(init_cash=1000.0, fee=0.001, fee_mult=1.0))
        res_2x = run_benchmarks(closes, d0, 30, config=BenchmarkConfig(init_cash=1000.0, fee=0.001, fee_mult=2.0))
        names = [r['name'] for r in res_1x['comparison']]
        self.assertEqual(names, ['B01', 'B03', 'B04', 'B03_B04_50_50', 'B_RISK_MATCHED'])

        # B01 全现金零成本
        b01 = res_1x['benchmarks']['B01']['summary']
        self.assertEqual(b01['final_equity'], 1000.0)
        self.assertEqual(b01['fees_total'], 0.0)
        self.assertEqual(b01['fills'], 0)

        # B03_B04_50_50 逐日净值 == 两独立子账户净值之和
        comb = res_1x['benchmarks']['B03_B04_50_50']
        for row in comb['daily']:
            self.assertAlmostEqual(row['equity'], row['sub_b03_equity'] + row['sub_b04_equity'], places=4)

        # 2x 成本严格增加费用
        self.assertGreater(
            res_2x['benchmarks']['B03_B04_50_50']['summary']['fees_total'],
            res_1x['benchmarks']['B03_B04_50_50']['summary']['fees_total'],
        )

        # B_RISK_MATCHED 无前视：篡改 d0+15 之后的未来价格，<= d0+15 净值曲线 100% 不变
        closes_tampered = {s: dict(v) for s, v in closes.items()}
        for s in closes_tampered:
            for d in range(d0 + 16, d0 + n_days + 5):
                closes_tampered[s][d] = '99999.0'
        res_tamp = run_benchmarks(closes_tampered, d0, 30, config=BenchmarkConfig(init_cash=1000.0, fee=0.001))
        rm_a = [r['equity'] for r in res_1x['benchmarks']['B_RISK_MATCHED']['daily'] if r['day'] <= d0 + 15]
        rm_b = [r['equity'] for r in res_tamp['benchmarks']['B_RISK_MATCHED']['daily'] if r['day'] <= d0 + 15]
        self.assertEqual(rm_a, rm_b)

        # CLI `chumen benchmarks` 入口烟测
        with tempfile.TemporaryDirectory() as tmp:
            ev_dir = Path(tmp) / 'eval'
            ev_dir.mkdir(parents=True)
            for sym, series in closes.items():
                rows = [[d * 86_400_000, px, px, px, px, '0', (d + 1) * 86_400_000 - 1, '1000000']
                        for d, px in sorted(series.items())]
                (ev_dir / f'klines-{sym}.json').write_text(json.dumps(dict(symbol=sym, rows=rows)), encoding='utf-8')
            buf = io.StringIO()
            with redirect_stdout(buf):
                cli_main(['benchmarks', '--data-dir', tmp, '--start', str(d0), '--days', '14', '--fee-mult', '2.0', '--json'])
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload['config']['fee_mult'], 2.0)
            self.assertEqual(len(payload['comparison']), 5)

            # 省略 --data-dir 时应自动回退读取 CHUMEN_DATA（get_data_dir()）
            buf_env = io.StringIO()
            with patch.dict(os.environ, {'CHUMEN_DATA': tmp}), redirect_stdout(buf_env):
                cli_main(['benchmarks', '--start', str(d0), '--days', '14', '--json'])
            payload_env = json.loads(buf_env.getvalue())
            self.assertEqual(payload_env['config']['fee_mult'], 1.0)
            self.assertEqual(len(payload_env['comparison']), 5)

    def test_judge_four_boundary_cases_and_no_total_score(self):
        def _assert_no_total_score(obj):
            forbidden = {'total_score', 'score', 'weighted_score', 'grade', 'rank_score'}
            self.assertFalse(set(obj) & forbidden, f'发现禁止的总分字段: {set(obj) & forbidden}')

        # 判例 1：刚好过线
        elig_pass = dict(status='passed', checks={k: dict(status='pass', passed=True) for k in range(8)})
        ev1 = evaluate_graduation(
            dict(
                excess_return_vs_main_bench=0.01,
                excess_return_2x_cost=0.01,
                max_drawdown_pct=-25.0,
                sharpe=0.5,
                win_rate_windows=0.5,
                risk_matched_excess=0.01,
            ),
            eligibility=elig_pass,
        )
        _assert_no_total_score(ev1)
        self.assertEqual(ev1['verdict'], 'passed')
        self.assertEqual(ev1['criteria_passed'], 6)
        self.assertTrue(all(c['margin'] >= 0 for c in ev1['criteria']))

        # 判例 2：单项失败（Sharpe 低于 0.5）
        ev2 = evaluate_graduation(
            dict(
                excess_return_vs_main_bench=5.0,
                excess_return_2x_cost=3.0,
                max_drawdown_pct=-10.0,
                sharpe=0.49,
                win_rate_windows=0.75,
                risk_matched_excess=2.0,
            ),
            eligibility=elig_pass,
        )
        _assert_no_total_score(ev2)
        self.assertEqual(ev2['verdict'], 'failed')
        self.assertEqual(ev2['criteria_failed'], 1)
        sh_c = next(c for c in ev2['criteria'] if c['metric_key'] == 'sharpe')
        self.assertAlmostEqual(sh_c['margin'], -0.01, places=4)

        # 判例 3：缺项（pending_verification）
        ev3 = evaluate_graduation(
            dict(
                excess_return_vs_main_bench=5.0,
                excess_return_2x_cost=None,
                max_drawdown_pct=-10.0,
                sharpe=1.2,
                win_rate_windows=0.75,
                risk_matched_excess=2.0,
            ),
            eligibility=elig_pass,
        )
        _assert_no_total_score(ev3)
        self.assertEqual(ev3['verdict'], 'pending_verification')
        self.assertEqual(ev3['criteria_pending'], 1)

        # 判例 4：污染无效（verify_run 检出 gnews_lag_days=0 与 btc_pct 泄题）
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            (td / 'run_manifest.json').write_text(json.dumps(dict(
                git_commit='abc', seed=1, macro_lag_days=0, gnews_lag_days=0,
                exclude_macro=False, strict_anon=True, aliased=True, fee=0.001, slippage_bps=0.0,
            )), encoding='utf-8')
            (td / 'summary.json').write_text(json.dumps(dict(
                max_drawdown_pct=-5.0, fees_total=1.0, turnover_x=1.0, unfilled_orders_at_end=0, orders_total=0,
            )), encoding='utf-8')
            (td / 'ledger.jsonl').write_text(json.dumps(dict(
                seq=1, kind='MEMORY', data=dict(bench=dict(ew_pct=1.0, btc_pct=2.0)),
            )) + '\n', encoding='utf-8')
            vr_bad = verify_run(td)
            self.assertEqual(vr_bad['status'], 'contaminated_invalid')
            ev4 = evaluate_graduation(
                dict(
                    excess_return_vs_main_bench=50.0,
                    excess_return_2x_cost=40.0,
                    max_drawdown_pct=-1.0,
                    sharpe=5.0,
                    win_rate_windows=1.0,
                    risk_matched_excess=30.0,
                ),
                eligibility=vr_bad,
            )
            _assert_no_total_score(ev4)
            self.assertEqual(ev4['verdict'], 'contaminated_invalid')


if __name__ == '__main__':
    unittest.main()
