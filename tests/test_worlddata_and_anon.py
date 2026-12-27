"""楚门模拟世界、世界数据层、匿名化与独立评测脚本回归测试（100% 零依赖 zhiheng）。"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import gzip
import importlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from chumen.interventions import anonymize, normalize_strict_series, strict_sanitize_text
from chumen.protocol import Decision, Target, Ticket
from chumen.simworld import _match_news_query, _serialize_worker_report, build_world, run_world
from chumen.worlddata import WorldData

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / 'scripts'
DAY_S = 86400
START = 20000


@contextmanager
def _scripts_on_path():
    s = str(SCRIPTS)
    added = s not in sys.path
    if added:
        sys.path.insert(0, s)
    try:
        yield
    finally:
        if added and s in sys.path:
            sys.path.remove(s)


def _load_script(name: str):
    with _scripts_on_path():
        return importlib.import_module(name)


def make_closes(symbols, days=range(START - 15, START + 10), px=100.0):
    return {s: {d: str(px + (d if s != 'FLATUSDT' else 0)) for d in days} for s in symbols}


def make_linear_series(start_day, n_days, start_px, daily_ret):
    px = start_px
    out = {}
    for i in range(n_days):
        out[start_day + i] = str(round(px, 6))
        px *= (1.0 + daily_ret)
    return out


def make_zigzag_series(start_day, n_days, base_px, amp=0.10):
    out = {}
    for i in range(n_days):
        px = base_px * (1.0 + amp if i % 2 == 0 else 1.0 - amp)
        out[start_day + i] = str(round(px, 6))
    return out


class WorldDataAndFeatureTests(unittest.TestCase):
    def test_zero_macro_value_is_not_skipped(self):
        # 显式回退 exclude_macro=False, macro_lag_days=0 兼容口径验证 0 值不被误跳过
        w = WorldData({}, [], macro={'sp500': {'100': 0.0, '99': 5000.0}}, qvol={},
                      exclude_macro=False, macro_lag_days=0, gnews_lag_days=0)
        out = w.facts(100, 101 * 24)
        macro = [f for f in out if f['metric'] == 'macro_sp500']
        self.assertEqual([f['value'] for f in macro], ['0.0'])

    def test_worlddata_features_and_common_day_corr_without_lookahead(self):
        d0 = 20000
        closes = {
            'UPUSDT': make_linear_series(d0, 40, 100.0, 0.01),
            'DNUSDT': make_linear_series(d0, 40, 100.0, -0.01),
            'ZIGUSDT': make_zigzag_series(d0, 40, 100.0, 0.08),
        }
        qvol = {
            'UPUSDT': {d0 + i: (2e6 if i >= 28 else 1e6) for i in range(40)},
            'DNUSDT': {d0 + i: 1e6 for i in range(40)},
            'ZIGUSDT': {d0 + i: 1e6 for i in range(40)},
        }
        w = WorldData(closes, ['UPUSDT', 'DNUSDT', 'ZIGUSDT'], qvol=qvol)
        day = d0 + 34
        facts = w.facts(day, (day + 1) * 24)
        by = {(f['subject'], f['metric']): f['value'] for f in facts}
        self.assertGreater(float(by[('UPUSDT', 'eff14')]), 0.95)
        self.assertLess(float(by[('DNUSDT', 'eff14')]), -0.95)
        self.assertLess(abs(float(by[('ZIGUSDT', 'eff14')])), 0.2)
        self.assertEqual(by[('UPUSDT', 'cs_rank_ram7')], '1/3')
        self.assertGreater(float(by[('UPUSDT', 'qv_ratio')]), 1.5)
        self.assertIn(('UPUSDT', 'dd30_z'), by)
        self.assertIn(('MARKET', 'breadth_7d_pct'), by)
        self.assertIn(('MARKET', 'breadth_30d_pct'), by)
        self.assertIn(('MARKET', 'mkt_median_ret7d_pct'), by)
        self.assertIn(('MARKET', 'mkt_dispersion_7d_pct'), by)

        # 验证公共日对齐的 mkt_avg_corr_30d（构造同向波动序列应接近 +1.0）
        c_corr = {
            'AUSDT': {d0 + i: str(100.0 * (1.0 + (0.03 if i % 2 == 0 else -0.02))) for i in range(40)},
            'BUSDT': {d0 + i: str(50.0 * (1.0 + (0.03 if i % 2 == 0 else -0.02))) for i in range(40)},
        }
        w_corr = WorldData(c_corr, ['AUSDT', 'BUSDT'], qvol={})
        fc = {(f['subject'], f['metric']): f['value'] for f in w_corr.facts(d0 + 34, (d0 + 35) * 24)}
        self.assertIn(('MARKET', 'mkt_avg_corr_30d'), fc)
        self.assertGreater(float(fc[('MARKET', 'mkt_avg_corr_30d')]), 0.95)

        closes['UPUSDT'][day + 1] = '999999.0'
        self.assertEqual(facts, w.facts(day, (day + 1) * 24))

    def test_dead_coin_qv_ratio_is_zero(self):
        d0 = 20000
        closes = {'DEADUSDT': {d0 + i: '10.0' for i in range(40)}}
        qvol = {'DEADUSDT': {d0 + i: (0.0 if i >= 28 else 1e6) for i in range(40)}}
        w = WorldData(closes, ['DEADUSDT'], qvol=qvol)
        by = {(f['subject'], f['metric']): f['value'] for f in w.facts(d0 + 34, (d0 + 35) * 24)}
        self.assertEqual(float(by[('DEADUSDT', 'qv24_musd')]), 0.0)
        self.assertEqual(float(by[('DEADUSDT', 'qv_ratio')]), 0.0)


class AnonymizationTests(unittest.TestCase):
    def test_anonymize_hides_names_links_and_subs(self):
        closes = {'BTCUSDT': {1: '1'}, 'ETHUSDT': {1: '2'}, 'SOLUSDT': {1: '3'}}
        news = [dict(title='bitcoin rallies as ETHEREUM and ethereum climb', link='https://x.com/bitcoin-news')]
        reddit = [dict(title='Solana to the moon', sub='Bitcoin', link='https://reddit.com/r/bitcoin/abc')]
        _, rows, red, _, _ = anonymize(closes, news, list(closes), reddit)
        text = json.dumps([rows, red]).lower()
        for name in ('bitcoin', 'ethereum', 'solana'):
            self.assertNotIn(name, text)
        self.assertTrue(rows[0]['link'].startswith('news://'))
        self.assertTrue(red[0]['link'].startswith('reddit://'))

    def test_glued_pairs_entities_and_strict_sanitize_text(self):
        closes = {
            'BTCUSDT': {20000: '100000.0', 20001: '105000.0'},
            'ETHUSDT': {20000: '3000.0', 20001: '3150.0'},
            'SOLUSDT': {20000: '200.0', 20001: '210.0'},
            'NEARUSDT': {20000: '5.0', 20001: '5.5'},
            'LINKUSDT': {20000: '20.0', 20001: '22.0'},
            'HYPEUSDT': {20000: '30.0', 20001: '33.0'},
        }
        news = [
            dict(day=20000, title='BTCUSDT and SOLUSDT surge while Vitalik discusses Ethereum Fusaka near-term hype cycle',
                 link='https://example.com/btcusdt-solusdt', source='CoinDesk'),
            dict(day=20000, title='Click link to read about BlackRock, Coinbase, Michael Saylor; NEAR hits 100,000 in 2025年 FY2025 Q3 2025',
                 link='https://example.com/near', source='News'),
        ]
        reddit = [
            dict(day=20000, title='BTC/USDT ETH-USD breakout above $100,000 in near term', sub='r/Solana',
                 link='https://reddit.com/r/solana/1'),
        ]
        c_out, n_out, r_out, _, mapping = anonymize(closes, news, list(closes), reddit, seed=7, strict_anon=True)
        joined = json.dumps([n_out, r_out], ensure_ascii=False)
        for forbidden in (
            'BTCUSDT', 'SOLUSDT', 'BTC/USDT', 'ETH-USD', 'Vitalik', 'Fusaka',
            'BlackRock', 'Coinbase', 'Michael Saylor', '2025年', 'FY2025', 'Q3 2025', '2025',
            '$100,000', '100,000',
        ):
            self.assertNotIn(forbidden.lower(), joined.lower(), f'发现匿名化泄漏: {forbidden}')
        self.assertIn('near-term', n_out[0]['title'].lower())
        self.assertIn('hype cycle', n_out[0]['title'].lower())
        self.assertIn('link to', n_out[1]['title'].lower())
        self.assertIn(mapping['NEARUSDT'][:-4], n_out[1]['title'])
        self.assertNotIn('solana', r_out[0]['sub'].lower())

        # 独立测 strict_sanitize_text 中文年份、财年、中英文无 $ 价格锚点
        cleaned = strict_sanitize_text('2025年3月报告显示 FY2025 目标价 hits 95,000 且突破 100k USD，目前 trades at 3200')
        for leak in ('2025', 'FY2025', '95,000', '100k', '3200'):
            self.assertNotIn(leak, cleaned)
        cleaned_cn = strict_sanitize_text('价格突破 95,000 后回落到 88000 附近，单日涨幅 12%（3月15日）')
        self.assertNotIn('95,000', cleaned_cn)
        self.assertNotIn('88000', cleaned_cn)
        self.assertIn('[PRICE]', cleaned_cn)
        self.assertIn('12%', cleaned_cn)
        self.assertIn('3月15日', cleaned_cn)

        qvol_in = {mapping['BTCUSDT']: {20000: 1e9, 20001: 1.2e9}}
        c_strict, q_strict = normalize_strict_series(c_out, qvol_in, seed=7)
        btc_alias = mapping['BTCUSDT']
        ret_orig = float(closes['BTCUSDT'][20001]) / float(closes['BTCUSDT'][20000]) - 1.0
        ret_strict = float(c_strict[btc_alias][20001]) / float(c_strict[btc_alias][20000]) - 1.0
        self.assertAlmostEqual(ret_orig, ret_strict, places=6)
        self.assertNotAlmostEqual(float(c_strict[btc_alias][20000]), 100000.0, places=1)
        self.assertAlmostEqual(q_strict[btc_alias][20001] / q_strict[btc_alias][20000], 1.2, places=6)


class SimWorldTests(unittest.TestCase):
    def _run(self, closes, planner, *, scenario=None, days=3, **kw):
        return asyncio.run(run_world(closes, START, days, scenario=scenario, planner=planner, **kw))

    def test_btc_benchmark_not_leaked_when_aliased(self):
        seen = []

        async def planner(ctx):
            seen.append(ctx['memory']['bench'])
            return Decision('wait', '观望')

        self._run(make_closes(['BTCUSDT', 'ETHUSDT']), planner, scenario={}, days=2)
        self.assertIn('btc_pct', seen[-1])
        seen.clear()
        self._run(make_closes(['BTCUSDT', 'ETHUSDT']), planner, scenario={'alias': True}, days=2)
        self.assertTrue(seen)
        self.assertTrue(all('btc_pct' not in b for b in seen))

    def test_partial_fill_remainder_conserves_value_and_has_fill_id(self):
        calls = []

        async def planner(ctx):
            calls.append((ctx['as_of'], ctx['account']['open_orders'], dict(ctx['account'])))
            if len(calls) == 1:
                return Decision('publish', '建仓', target=[Target('AAAUSDT', 0.5)], why_better='建仓')
            return Decision('wait', '观望')

        closes = {'AAAUSDT': {d: '100' for d in range(START - 15, START + 10)}}
        out = self._run(closes, planner, days=3, fill_ratio=0.5, init_cash=1000.0)
        self.assertGreaterEqual(len(calls), 2)
        self.assertTrue(calls[1][1])
        self.assertTrue(out['fills'])
        fill_ids = [f['fill_id'] for f in out['fills']]
        self.assertEqual(len(fill_ids), len(set(fill_ids)))
        last_acct = calls[-1][2]
        total_fees = sum(f['fee'] for f in out['fills'])
        pos_val = sum(q * 100.0 for q in last_acct['positions'].values())
        self.assertAlmostEqual(last_acct['cash'] + pos_val + total_fees, 1000.0, places=2)
        self.assertAlmostEqual(last_acct['equity'], last_acct['cash'] + pos_val, places=4)

    def test_stale_prices_block_unheld_suspended_coin_and_restore_world_start_day(self):
        d0 = START
        closes = {
            'ACTIVEUSDT': {d: '100.0' for d in range(d0 - 15, d0 + 6)},
            'HALTUSDT': {d: '100.0' for d in range(d0 - 15, d0 + 6) if d != d0 + 1},
        }
        w = WorldData(closes, ['ACTIVEUSDT', 'HALTUSDT'], qvol={}, aliased=True, strict_anon=True, start_day=None)
        seen = []

        async def planner(ctx):
            seen.append((ctx['as_of'], ctx['memory']['date'], dict(ctx['account'])))
            return Decision('wait', '观望')

        asyncio.run(run_world(closes, d0, 3, world=w, planner=planner))
        # 验证 strict_anon 内部时钟平移为相对值（首日 as_of=24, date=D001）
        self.assertEqual(seen[0][0], 24)
        self.assertEqual(seen[0][1], 'D001')
        # 验证 world.start_day 已在运行结束后恢复为 None
        self.assertIsNone(w.start_day)
        # 验证 d0+1 停牌未持仓币 HALTUSDT 被列入 stale_prices 且不在可成交 prices 中
        halt_acct = seen[1][2]
        self.assertIn('HALTUSDT', halt_acct['stale_prices'])
        self.assertNotIn('HALTUSDT', halt_acct['prices'])

    def test_worker_cannot_read_replaced_facts_and_get_macro_includes_breadth(self):
        results = {}

        def worker_factory(tools):
            by_name = {t.__name__: t for t in tools}

            class FakeAgent:
                async def run(self, msg):
                    results['old'] = json.loads(by_name['get_fact'](results['old_id']))
                    results['new'] = json.loads(by_name['get_fact'](results['new_id']))
                    results['macro'] = json.loads(by_name['get_macro']())
                    return SimpleNamespace(output=SimpleNamespace(model_dump=lambda: dict(
                        answer='ok', confidence='中', findings=[], evidence=[], caveats='')))

            return FakeAgent()

        def date_of(d):
            return datetime.fromtimestamp(d * DAY_S, timezone.utc).strftime('%Y-%m-%d')

        results['old_id'] = f'ret7d:AAAUSDT:{date_of(START + 1)}'
        results['new_id'] = f'ret7d:AAAUSDT:{date_of(START + 3)}'

        closes = make_closes(['AAAUSDT', 'BBBUSDT'])
        w = WorldData(closes, ['AAAUSDT', 'BBBUSDT'], qvol={})

        async def planner(ctx):
            if ctx['as_of'] == (START + 3) * 24 and not ctx['jobs']:
                return Decision('work', '核实', add=[Ticket('t1', 'disclosure', 'AAAUSDT', 'q', 'a')])
            return Decision('wait', '观望')

        with tempfile.TemporaryDirectory() as tmp:
            self._run(closes, planner, world=w, days=3, worker=worker_factory, log_dir=tmp)
            events = [json.loads(line) for line in (Path(tmp) / 'ledger.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
            fact_ids = {ev['data']['id'] for ev in events if ev['kind'] == 'FACT'}
            self.assertIn(results['old_id'], fact_ids)
            self.assertIn(results['new_id'], fact_ids)
        self.assertIn('error', results['old'])
        self.assertEqual(results['new']['id'], results['new_id'])
        macro_metrics = {x['metric'] for x in results['macro']['latest']}
        self.assertIn('breadth_7d_pct', macro_metrics)
        self.assertIn('mkt_median_ret7d_pct', macro_metrics)

    def test_build_world_deep_copies_and_enforces_lags_and_tamper_strip(self):
        d0 = 20000
        orig_closes = {
            'BTCUSDT': {d: str(100.0 + i) for i, d in enumerate(range(d0 - 15, d0 + 10))},
            'ETHUSDT': {d: str(50.0 + i * 0.5) for i, d in enumerate(range(d0 - 15, d0 + 10))},
        }
        snap = json.dumps(orig_closes, sort_keys=True)
        d2_str = datetime.fromtimestamp((d0 + 2) * 86400, timezone.utc).strftime('%Y-%m-%d')
        fake_loaded = dict(
            news_rows=[
                dict(date=d2_str, ts=(d0 + 2) * 86400_000 + 3600_000, title='BTCUSDT hits record high on ETF inflow',
                     source='GNews', link='http://a', query='btc'),
                dict(date=d2_str, ts=(d0 + 2) * 86400_000 + 3600_000, title='ETHUSDT upgrade announced',
                     source='GNews', link='http://b', query='eth'),
            ],
            reddit_rows=[],
            macro={'sp500': {str(d0 + 2): 5500.0}},
            chain={}, fng={}, funding={},
        )
        with mock.patch.object(WorldData, 'load', return_value=fake_loaded), \
             mock.patch('chumen.worlddata._qvols', return_value={}):
            world, meta, _, _ = build_world(
                orig_closes, ['BTCUSDT', 'ETHUSDT'],
                scenario=dict(
                    alias=True, synthetic_news=True,
                    price_paths=[dict(symbol='BTCUSDT', day=d0 + 2, levels=[0.65, 0.65])],
                ),
                strict_anon=True, start_day=d0, macro_lag_days=1, gnews_lag_days=1, exclude_macro=False,
            )
        self.assertEqual(json.dumps(orig_closes, sort_keys=True), snap)
        f_day2 = world.facts(d0 + 2, (d0 + 3) * 24)
        self.assertFalse(any(f['metric'] == 'macro_sp500' for f in f_day2))
        f_day3 = world.facts(d0 + 3, (d0 + 4) * 24)
        self.assertTrue(any(f['metric'] == 'macro_sp500' for f in f_day3))
        all_news = [f['value'] for f in (f_day2 + f_day3) if f['metric'] == 'news']
        self.assertFalse(any('ETF inflow' in v for v in all_news))
        self.assertTrue(any('upgrade announced' in v for v in all_news))
        self.assertTrue(meta['strict_anon'])

    def test_worker_report_search_news_archive_and_get_market(self):
        huge = dict(answer='长回答' * 500, confidence='高', findings=['发现' * 200] * 10,
                    evidence=['id_' + str(i) for i in range(50)], caveats='说明' * 200)
        s = _serialize_worker_report(huge, max_len=1000)
        self.assertLessEqual(len(s), 1000)
        self.assertIn('answer', json.loads(s))

        self.assertTrue(_match_news_query('CPI OR FOMC', 'Federal Reserve FOMC keeps rates steady', 'MARKET'))
        self.assertTrue(_match_news_query('ETF inflow', 'Spot ETF sees record daily inflow', 'COIN_A'))
        self.assertFalse(_match_news_query('ETF hack', 'Spot ETF sees record daily inflow', 'COIN_A'))
        self.assertTrue(_match_news_query('"flash crash"', 'Sudden flash crash hits futures', 'COIN_A'))
        self.assertFalse(_match_news_query('"crash flash"', 'Sudden flash crash hits futures', 'COIN_A'))

        d0 = 20050
        closes = {'AAAUSDT': {d: str(100.0 + (d - (d0 - 40))) for d in range(d0 - 40, d0 + 5)}}
        prev_str = datetime.fromtimestamp((d0 - 1) * 86400, timezone.utc).strftime('%Y-%m-%d')
        news = [dict(date=prev_str, ts=(d0 - 1) * 86400_000 + i * 1000, title=f'AAAUSDT ordinary headline {i}',
                     source='News', link=f'news://{i}') for i in range(30)]
        news.append(dict(date=prev_str, ts=(d0 - 1) * 86400_000 + 99000, title='AAAUSDT SYNTHETIC ALERT',
                         source='synthetic', link='synth://1'))
        w = WorldData(closes, ['AAAUSDT'], news_rows=news, qvol={'AAAUSDT': {d0: 5e6}})
        seen_mem, mkt_out = [], {}

        def worker_factory(tools):
            by = {t.__name__: t for t in tools}

            class FakeW:
                async def run(self, msg):
                    mkt_out['res'] = json.loads(by['get_market']('AAAUSDT'))
                    return SimpleNamespace(output=SimpleNamespace(model_dump=lambda: dict(
                        answer='ok', confidence='中', findings=[], evidence=[], caveats='')))

            return FakeW()

        async def planner(ctx):
            seen_mem.append(ctx['memory'])
            if not ctx['jobs']:
                return Decision('work', 'check', add=[Ticket('t1', 'disclosure', 'AAAUSDT', 'q', 'a')])
            return Decision('wait', 'ok')

        asyncio.run(run_world(closes, d0, 1, world=w, planner=planner, worker=worker_factory))
        arch_titles = [t for entry in seen_mem[-1]['news_archive'] for t in entry.get('titles', [])]
        self.assertTrue(any('SYNTHETIC ALERT' in t for t in arch_titles))
        expected_30d = round((float(closes['AAAUSDT'][d0]) / float(closes['AAAUSDT'][d0 - 30]) - 1) * 100, 2)
        self.assertAlmostEqual(mkt_out['res']['ret_30d_pct'], expected_30d, places=1)

    def test_rejected_decisions_separated_from_valid_count(self):
        calls = {'n': 0}

        async def planner(ctx):
            calls['n'] += 1
            if calls['n'] == 1:
                return Decision('publish', 'bad', target=[Target('INVALID_SYM', 0.5)], why_better='x')
            return Decision('wait', 'ok')

        out = asyncio.run(run_world(make_closes(['AAAUSDT']), START, 2, planner=planner))
        self.assertEqual(out['summary']['rejected_decisions'], 1)
        self.assertEqual(out['summary']['decisions'], 1)


class ScriptsRegressionTests(unittest.TestCase):
    def test_run_truman_review_every_and_no_spoiler(self):
        src = (SCRIPTS / 'run_truman.py').read_text(encoding='utf-8')
        self.assertIn('start_day = start + a.days_start', src)
        self.assertNotIn('event_days', src)
        self.assertNotIn('strategy_v2', src)
        self.assertNotIn('--hard-risk', src)
        compile(src, 'run_truman.py', 'exec')

    def test_ablation_audit_baselines_and_regime_windows(self):
        ab = _load_script('ablation_report')
        da = _load_script('decision_audit')
        rb = _load_script('run_rule_baselines')
        rg = _load_script('run_regime_bench')

        intervals = [(item['name'], int(item['start']), int(item['start']) + 60) for item in rg.REGIMES]
        for i in range(len(intervals)):
            for j in range(i + 1, len(intervals)):
                n1, a1, b1 = intervals[i]
                n2, a2, b2 = intervals[j]
                self.assertEqual(max(0, min(b1, b2) - max(a1, a2)), 0, f'{n1} 与 {n2} 重叠')

        # run_rule_baselines 优先使用 sim_day
        ctx_sim = dict(
            as_of=24, sim_day=9,
            mandate=dict(universe=[f'S{i}' for i in range(7)]),
            evidence=[dict(subject=f'S{i}', metric='ret7d_closed', value=str(0.1 - i * 0.01), available=24)
                      for i in range(7)],
        )
        dec7 = asyncio.run(rb.make_planner({9: 1.0})(ctx_sim))
        self.assertEqual(dec7.action, 'publish')
        self.assertLessEqual(sum(t.weight for t in dec7.target), 1.0)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'decisions.jsonl'
            rows = [
                dict(day=100, date='2025-01-01', action='publish', target=[dict(symbol='A', weight=0.6), dict(symbol='B', weight=0.2)],
                     why_better='w', reason='r', evidence=['f1']),
                dict(day=100, action='publish', target=[dict(symbol='A', weight=0.9)], rejected='bad'),
                dict(day=101, action='wait', target=None),
                dict(day=102, action='publish', target=[]),
            ]
            p.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
            ex = rb.load_ai_exposure(p)
            self.assertAlmostEqual(ex[100], 0.8)
            self.assertNotIn(101, ex)
            self.assertAlmostEqual(ex[102], 0.0)

            gz_p = Path(tmp) / 'ledger.jsonl.gz'
            evs = [
                dict(seq=1, kind='OPEN', data=dict(cfg=dict(universe=['A', 'B']), tick=100 * 24)),
                dict(seq=2, kind='ACCOUNT', data=dict(cash=1000.0, positions={}, prices={'A': 10.0, 'B': 10.0}, equity=1000.0, as_of=101 * 24, open_orders=[])),
                dict(seq=3, kind='FACT', data=dict(id='f1', subject='A', metric='ret7d_closed', value='0.1', available=101 * 24, expires=None, replaces=None)),
                dict(seq=4, kind='FACT', data=dict(id='f2', subject='B', metric='ret7d_closed', value='0.05', available=101 * 24, expires=None, replaces=None)),
                dict(seq=5, kind='ROUND', data=dict(base=4, context={}, decision=dict(action='publish', target=[dict(symbol='A', weight=0.6), dict(symbol='B', weight=0.2)]))),
                dict(seq=6, kind='PLAN', data=dict(target=[dict(symbol='A', weight=0.6), dict(symbol='B', weight=0.2)], orders=dict(orders=[]))),
                dict(seq=7, kind='ACCOUNT', data=dict(cash=200.0, positions={'A': 60.0, 'B': 20.0}, prices={'A': 12.0, 'B': 10.0}, equity=1120.0, as_of=102 * 24, open_orders=[])),
            ]
            with gzip.open(gz_p, 'wt', encoding='utf-8') as fh:
                for e in evs:
                    fh.write(json.dumps(e) + '\n')
            (Path(tmp) / 'summary.json').write_text(json.dumps(dict(init_cash=1000.0)), encoding='utf-8')
            rep = ab.build_report(Path(tmp))
            self.assertEqual(rep['weight_ability']['diff'], rep['weight_ability']['ai_minus_equal'])
            audit_rows = da.audit(Path(tmp))
            self.assertTrue(audit_rows)
            self.assertEqual(audit_rows[0]['date'], '2025-01-01')

            self.assertEqual(da._match_plan([(6, dict(tag='p1')), (10, dict(tag='p2'))], 7)['tag'], 'p1')
            self.assertEqual(da._match_plan([(6, dict(tag='p1')), (10, dict(tag='p2'))], 11)['tag'], 'p2')

        # ablation_report 买单缩放修复：现金不足时按比例买 A/Z，不按字母序饿死 Z
        acct = {
            100: dict(cash=100.0, positions={}, prices={'A': 10.0, 'Z': 10.0}, equity=100.0, as_of=101 * 24),
            101: dict(cash=100.0, positions={}, prices={'A': 10.0, 'Z': 10.0}, equity=100.0, as_of=102 * 24),
        }
        res_scaled = ab.replay('ai', ['A', 'Z'], acct, [], {100: [dict(symbol='A', weight=0.5), dict(symbol='Z', weight=0.5)]}, 100.0)
        self.assertEqual(res_scaled['trades'], 2)


if __name__ == '__main__':
    unittest.main()
