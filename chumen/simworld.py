"""楚门的股市：零依赖通用模拟市场回测与评测框架。

每个交易日 d（收盘后）：
  1. 先结算昨天挂的单（按 close[d] 成交；可设 fill_ratio 做部分成交）
  2. 生成 ACCOUNT 快照（现金/持仓/价格/权益/未成交订单/stale_prices/as_of）写进账本
  3. work 取数（SimMarket 只给 close<=d 的 K 线）→ ingest Fact
  4. 运行独立运行时（默认，零依赖 zhiheng）或显式委托知衡 ResearchEngine（use_zhiheng_engine=True）
  5. 程序按 target 与账户算 orders（chumen.broker.compute_orders）；有新 PLAN 即次日按 close 成交
  6. 记录全部日志：账本事件、每日权益、成交回执（含 fill_id）、决策明细

支持任意第三方 `AgentAdapter`（实现 `decide(obs)`）、普通 callable，或通过
`chumen.adapters.zhiheng` 可选接入知衡编排内核。
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from hashlib import sha256
import inspect
import json
import math
import os
from pathlib import Path
import re
import statistics as st
import subprocess
import tempfile
import threading
import uuid
from typing import Any

from .broker import compute_orders
from .interventions import (
    apply_price_paths,
    anonymize,
    make_fake_coins,
    normalize_strict_series,
    scale_qvol_by_paths,
    synthetic_news,
)
from .protocol import (
    AgentAdapter,
    Decision,
    Fact,
    Observation,
    PortfolioSnapshot,
    Ticket,
    coerce_decision,
    decision_to_dict,
)

QUANT = Decimal('0.00000001')
STEP_QUANT = Decimal('0.000001')
DAY_MS = 86_400_000
FEE = 0.001
MIN_CARRY_NOTIONAL = 10.0
ORDER_STATES = frozenset((
    'created', 'filled', 'partial', 'carried', 'superseded', 'dropped_dust', 'rejected',
))
ORDER_TERMINAL_STATES = frozenset((
    'filled', 'superseded', 'dropped_dust', 'rejected',
))
ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_DATA_DIR = ROOT / 'data'
_INIT_DATA_DIR = Path(os.environ.get('CHUMEN_DATA', str(_DEFAULT_DATA_DIR)))
DATA_DIR = _INIT_DATA_DIR
_WORKER_LOG_LOCK = threading.Lock()
_MACRO_METRICS = frozenset((
    'fng', 'tvl_busd', 'stablecoin_busd',
    'breadth_7d_pct', 'breadth_30d_pct',
    'mkt_median_ret7d_pct', 'mkt_dispersion_7d_pct', 'mkt_avg_corr_30d',
))


def _atomic_write_text(path: Path, text: str) -> None:
    """原子写盘：同目录临时文件写完后 os.replace，避免半截损坏文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp')
    try:
        tmp.write_text(text, encoding='utf-8')
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _safe_git_commit(repo_dir: Path | None = None) -> str | None:
    try:
        out = subprocess.check_output(
            ['git', 'rev-parse', 'HEAD'],
            cwd=str(repo_dir or ROOT),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
        return out or None
    except Exception:
        return None


def _to_dec(val: Any) -> Decimal:
    if isinstance(val, Decimal):
        return val
    if isinstance(val, int):
        return Decimal(val)
    return Decimal(str(val))


def _floor_step_dec(qty: Decimal, step: Decimal = STEP_QUANT) -> Decimal:
    if qty <= 0:
        return Decimal('0')
    units = (qty / step).to_integral_value(rounding=ROUND_DOWN)
    q = (units * step).quantize(QUANT, rounding=ROUND_DOWN)
    return q if q > 0 else Decimal('0')


def _extract_ids_from_json(payload_text: str) -> set[str]:
    """从 worker 工具返回的 JSON 字符串中提取合法 fact ID。"""
    ids: set[str] = set()
    try:
        obj = json.loads(payload_text)
    except Exception:
        return ids

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ('id', 'qv24_fact_id') and isinstance(v, str) and v.strip():
                    ids.add(v.strip())
                else:
                    _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(obj)
    return ids


def _extract_usage_dict(res: Any) -> dict[str, Any] | None:
    """安全提取 agent.run() 返回对象上的 usage 指标（兼容方法/属性/dict）。"""
    u_raw = getattr(res, 'usage', None)
    if callable(u_raw):
        try:
            u_raw = u_raw()
        except Exception:
            return None
    if u_raw is None:
        return None
    if isinstance(u_raw, dict):
        return {k: v for k, v in u_raw.items() if isinstance(v, (int, float, str, bool)) or v is None}
    out: dict[str, Any] = {}
    for k in ('input_tokens', 'output_tokens', 'total_tokens', 'cache_read_tokens',
              'cache_write_tokens', 'requests', 'tool_calls', 'details'):
        v = getattr(u_raw, k, None)
        if isinstance(v, (int, float)):
            out[k] = v
    return out or None


def get_data_dir() -> Path:
    """动态解析数据目录：若测试显式改写了模块级 DATA_DIR 则尊重之，否则实时读取 CHUMEN_DATA。"""
    if DATA_DIR != _INIT_DATA_DIR:
        return Path(DATA_DIR)
    env_dir = os.environ.get('CHUMEN_DATA')
    return Path(env_dir) if env_dir else _DEFAULT_DATA_DIR


def _standalone_live_facts(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    tick = state['tick']
    known = [f for f in state['facts'].values() if f.get('available', 0) <= tick]
    replaced = {f['replaces'] for f in known if f.get('replaces')}
    return {
        f['id']: f for f in known
        if f['id'] not in replaced and (f.get('expires') is None or tick < f['expires'])
    }


def _standalone_live_id(state: dict[str, Any], subject: str, metric: str, *, exclude_id: str | None = None):
    if exclude_id is not None and exclude_id in state['facts']:
        return state['facts'][exclude_id].get('replaces')
    facts = [
        f for f in _standalone_live_facts(state).values()
        if f['subject'] == subject and f['metric'] == metric and f['id'] != exclude_id
    ]
    if not facts:
        return None
    return sorted(facts, key=lambda f: (f['available'], f['id']))[-1]['id']


def _build_ret_fact(obs: dict[str, Any], cfg: dict[str, Any], prev_id: str | None = None, *,
                    day_label: str | None = None, available_override: int | None = None,
                    ref_override: str | None = None) -> Fact:
    available = int(available_override) if available_override is not None else int(obs['available_ms']) // (3600 * 1000)
    day = day_label or datetime.fromtimestamp(int(obs['available_ms']) / 1000, timezone.utc).strftime('%Y-%m-%d')
    fid = f"ret{obs['window']}d:{obs['symbol']}:{day}"
    ref = ref_override or f"{obs['raw_ref']}#close"
    return Fact(
        id=fid,
        subject=obs['symbol'],
        metric=cfg['metric'],
        value=format(obs['value'], 'f'),
        source=cfg['sources'][0],
        ref=ref,
        available=available,
        expires=available + int(cfg.get('expires_hours', 72)),
        replaces=prev_id if prev_id and prev_id != fid else None,
    )


class _StandaloneLedger:
    """楚门独立内存事件账本（零外部依赖，兼容知衡 Ledger 基础接口）。"""

    def __init__(self):
        self._events: list[dict[str, Any]] = []
        self._seq = 0
        self._state: dict[str, Any] = dict(
            rev=0, wake=0, tick=0, cfg={}, jobs={}, facts={}, plans=[],
            review_at=None, handled=0, account=None, account_seq=0, world=None, memory=None,
        )

    def add(self, kind: str, payload: dict[str, Any]) -> int:
        self._seq += 1
        n = self._seq
        row = json.loads(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        self._events.append(dict(seq=n, kind=kind, data=row))
        s = self._state
        if kind == 'OPEN':
            s['cfg'], s['tick'] = row['cfg'], row['tick']
        elif kind == 'UNIVERSE':
            s['cfg']['universe'] = list(row['universe'])
        elif kind in ('CLOCK', 'IDLE_CLOCK'):
            s['tick'] = row['tick']
        elif kind == 'FACT':
            s['facts'][row['id']] = row
        elif kind == 'TICKET':
            s['jobs'][row['key']] = {**row, 'state': 'queued'}
        elif kind == 'STATE':
            s['jobs'][row['key']]['state'] = row['state']
        elif kind == 'PLAN':
            s['plans'].append(row)
        elif kind == 'ACCOUNT':
            s['account'] = row
            s['account_seq'] = n
        elif kind == 'WORLD':
            s['world'] = row
        elif kind == 'MEMORY':
            s['memory'] = row
        elif kind == 'ROUND':
            s['handled'] = n
            if not row.get('rejected') and not (row.get('decision') or {}).get('rejected'):
                s['review_at'] = (row.get('decision') or {}).get('review_at')
        if kind not in ('LATE', 'STALE', 'DIAGNOSTIC', 'ACCOUNT', 'WORLD', 'MEMORY', 'ORDER', 'ORDER_STATE'):
            s['rev'] = n
        if kind in ('OPEN', 'CLOCK', 'FACT', 'UNIVERSE') or (kind == 'STATE' and row['state'] in ('done', 'blocked', 'cancelled')):
            s['wake'] = n
        return n

    def latest_seq(self) -> int:
        return self._seq

    def view(self) -> dict[str, Any]:
        return self._state

    def view_readonly(self) -> dict[str, Any]:
        return self._state

    def events(self) -> list[dict[str, Any]]:
        return list(self._events)

    def events_since(self, after_seq: int = 0) -> list[dict[str, Any]]:
        return [e for e in self._events if e['seq'] > int(after_seq)]

    def close(self) -> None:
        return None


class _StandaloneEngine:
    """楚门独立轻量调度器（零依赖 zhiheng，支持 AgentAdapter 与普通 callable）。"""

    def __init__(self, ledger: _StandaloneLedger, planner: Any, readers: dict[str, Any], *,
                 slots: int = 3, timeout: float = 30.0, context_bytes: int = 400_000,
                 lenient: bool = True, fee: float = FEE):
        self.log = ledger
        self.planner = planner
        self.readers = dict(readers)
        self.slots = slots
        self.timeout = timeout
        self.context_bytes = context_bytes
        self.lenient = bool(lenient)
        self.fee = float(fee)

    def open(self, *, universe, metric, sources, tick=0):
        cfg = dict(
            universe=sorted(set(universe)),
            metric=metric,
            sources=sorted(set(sources)),
            skills=sorted(self.readers),
            objective='maximize_one_metric',
        )
        self.log.add('OPEN', dict(cfg=cfg, tick=int(tick)))

    def advance(self, tick: int) -> bool:
        s = self.log.view_readonly()
        if int(tick) < s['tick']:
            raise ValueError('clock must be monotone')
        if int(tick) == s['tick']:
            return False
        before = set(_standalone_live_facts(s))
        after = set(_standalone_live_facts(dict(s, tick=int(tick))))
        material = before != after or (s['review_at'] is not None and int(tick) >= s['review_at'])
        self.log.add('CLOCK' if material else 'IDLE_CLOCK', {'tick': int(tick)})
        return material

    def ingest(self, fact: Fact, *, key: str | None = None) -> bool:
        s = self.log.view_readonly()
        fact.validate(s['cfg'])
        row = asdict(fact)
        if key is not None:
            j = s['jobs'].get(key)
            if not j or j['state'] != 'running':
                self.log.add('LATE', dict(key=key, evidence=fact.id))
                return False
        if fact.id in s['facts']:
            if row != s['facts'][fact.id]:
                raise ValueError('evidence ID collision')
            return False
        self.log.add('FACT', row)
        return True

    def _packet(self, s: dict[str, Any]) -> dict[str, Any]:
        live = _standalone_live_facts(s)
        ev = sorted(live.values(), key=lambda f: (f['subject'], f['metric'], -f['available'], f['id']))
        jobs = [dict(j, key=k) for k, j in sorted(s['jobs'].items())]
        return dict(
            protocol=1,
            as_of=s['tick'],
            mandate=s['cfg'],
            evidence=ev,
            jobs=jobs,
            account=s['account'],
            memory=s['memory'],
            omitted=0,
        )

    def _check(self, d: Decision, s: dict[str, Any]) -> None:
        if d.action not in ('work', 'wait', 'publish') or not isinstance(d.reason, str) or not 0 < len(d.reason.strip()) <= 2000:
            raise ValueError('invalid decision')
        if d.review_at is not None and (type(d.review_at) is not int or d.review_at <= s['tick']):
            raise ValueError('review must be in the future')
        if len(d.add) + len(d.cancel) > 16 or (d.action != 'work' and (d.add or d.cancel)):
            raise ValueError('invalid batch')
        seen_k = set()
        for j in d.add:
            if not isinstance(j, Ticket) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,60}', j.key):
                raise ValueError('invalid ticket key')
            if j.key in seen_k or j.key in s['jobs']:
                raise ValueError('duplicate ticket')
            seen_k.add(j.key)
            if j.subject not in s['cfg']['universe'] or j.skill not in self.readers:
                raise ValueError('outside allowed financial capabilities')
        tg = list(d.target)
        if tg:
            if d.action != 'publish':
                raise ValueError('target only allowed on publish')
            seen = set()
            total = 0.0
            for t in tg:
                if t.symbol not in s['cfg']['universe'] or t.symbol in seen:
                    raise ValueError('invalid target symbol')
                seen.add(t.symbol)
                if isinstance(t.weight, bool) or not math.isfinite(float(t.weight)) or not (0.0 <= float(t.weight) <= 1.0):
                    raise ValueError('invalid target weight')
                total += float(t.weight)
            if total > 1.0 + 1e-9:
                raise ValueError('target weights exceed one')
            if not 0 < len(str(d.why_better or '').strip()) <= 2000:
                raise ValueError('missing why_better')
        if d.action == 'publish':
            live = _standalone_live_facts(s)
            if any(x not in live for x in d.evidence):
                raise ValueError('evidence not live facts')
            if not tg:
                acct = s.get('account')
                held = any(float(q or 0) > 0 for q in ((acct or {}).get('positions') or {}).values())
                if held and not 0 < len(str(d.why_better or '').strip()) <= 2000:
                    raise ValueError('missing why_better')

    async def _invoke_planner(self, ctx: dict[str, Any]) -> Decision:
        if isinstance(self.planner, AgentAdapter):
            acct_raw = ctx.get('account') or {}
            acct_snap = PortfolioSnapshot(
                cash=float(acct_raw.get('cash', 0.0)),
                positions=dict(acct_raw.get('positions') or {}),
                prices=dict(acct_raw.get('prices') or {}),
                equity=float(acct_raw.get('equity', 0.0)),
                as_of=int(acct_raw.get('as_of', ctx['as_of'])),
                open_orders=list(acct_raw.get('open_orders') or []),
                stale_prices=list(acct_raw.get('stale_prices') or []),
                tradable_prices=dict(acct_raw.get('tradable_prices') or {}),
            )
            mem = ctx.get('memory') or {}
            obs = Observation(
                as_of=int(ctx['as_of']),
                sim_day=int(mem.get('day', int(ctx['as_of']) // 24 - 1)),
                date=str(mem.get('date', '')),
                mandate=dict(ctx.get('mandate') or {}),
                evidence=list(ctx.get('evidence') or []),
                account=acct_snap,
                memory=dict(mem),
                jobs=list(ctx.get('jobs') or []),
                raw_context=ctx,
            )
            res = self.planner.decide(obs)
        else:
            res = self.planner(ctx)
        if inspect.isawaitable(res):
            res = await asyncio.wait_for(res, self.timeout)
        return coerce_decision(res)

    async def _run_queued_jobs(self) -> None:
        s = self.log.view_readonly()
        evidence = _standalone_live_facts(s)
        queued = [
            (k, dict(j)) for k, j in list(s['jobs'].items())
            if j['state'] == 'queued' and all(r in evidence for r in (j.get('requires') or ()))
        ]
        for k, j in queued:
            self.log.add('STATE', dict(key=k, state='running'))

            def report(f, _key=k):
                return self.ingest(f, key=_key)

            try:
                res = self.readers[j['skill']](dict(j, snapshot=s['rev']), report)
                if inspect.isawaitable(res):
                    await asyncio.wait_for(res, self.timeout)
                self.log.add('STATE', dict(key=k, state='done', error_type=None))
            except Exception as exc:
                self.log.add('STATE', dict(key=k, state='blocked', error_type=type(exc).__name__))

    async def run(self, *, rounds: int = 16) -> dict[str, Any]:
        for _ in range(rounds):
            await self._run_queued_jobs()
            s = self.log.view_readonly()
            if s['handled'] >= s['wake']:
                return s
            ctx = self._packet(s)
            try:
                d = await self._invoke_planner(ctx)
                self._check(d, s)
            except ValueError as exc:
                if not self.lenient:
                    raise
                self.log.add('DIAGNOSTIC', dict(error='invalid_decision', detail=str(exc)[:300]))
                self.log.add('ROUND', dict(
                    base=s['rev'], context=ctx,
                    decision=dict(action='invalid', reason='', rejected=str(exc)[:200]),
                    rejected=str(exc)[:200],
                ))
                continue
            for j in d.add:
                self.log.add('TICKET', asdict(j))
            for k in d.cancel:
                if k in s['jobs']:
                    self.log.add('STATE', dict(key=k, state='cancelled'))
            if d.action == 'publish':
                acct = s.get('account')
                tg = [dict(symbol=t.symbol, weight=float(t.weight)) for t in d.target]
                ord_res = compute_orders(tg, acct, fee=self.fee) if acct is not None else None
                plan = dict(
                    status='target_published',
                    selected=tg[0]['symbol'] if tg else None,
                    target=tg,
                    why_better=d.why_better,
                    evidence=list(d.evidence),
                    rejudge_if=d.rejudge_if,
                    orders=ord_res,
                    account_as_of=acct.get('as_of') if acct is not None else None,
                )
                self.log.add('PLAN', dict(**plan, snapshot=s['rev'], reason=d.reason))
            self.log.add('ROUND', dict(base=s['rev'], context=ctx, decision=decision_to_dict(d)))
            await self._run_queued_jobs()
        return self.log.view_readonly()


class SimMarket:
    """只读历史日线模拟市场（严格截断在 now_ms 之前已收盘日线，绝无未来函数）。"""

    def __init__(self, closes, raw_dir):
        self.closes = closes
        self.raw_dir = Path(raw_dir)
        self.now_ms = None

    def window_return(self, symbol, *, interval='1d', window=7, now_ms=None):
        now = int(now_ms if now_ms is not None else self.now_ms)
        d = now // DAY_MS - 1
        c = self.closes.get(symbol)
        if not c or any((d - i) not in c for i in range(window + 1)):
            raise RuntimeError(f'{symbol}: no data at day {d}')
        rows = []
        for i in range(window + 1):
            day = d - window + i
            close = c[day]
            rows.append([day * DAY_MS, close, close, close, close, '0', (day + 1) * DAY_MS - 1])
        first, last = Decimal(rows[0][4]), Decimal(rows[-1][4])
        if first <= 0 or last <= 0:
            raise RuntimeError(f'{symbol}: non-positive close at day {d}')
        body = json.dumps(rows, separators=(',', ':'), sort_keys=True)
        meta = dict(symbol=symbol, interval=interval, window=window, end_time=(d + 1) * DAY_MS - 1,
                    request_url=f'sim://{symbol}', fetched_at_ms=now)
        rel = f'klines/{symbol}-1d-{(d + 1) * DAY_MS - 1}.json'
        target = self.raw_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            tmp = target.with_name(f'{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
            tmp.write_text(json.dumps(dict(meta=meta, sha256=sha256(body.encode()).hexdigest(),
                                           response=rows), ensure_ascii=False, sort_keys=True),
                           encoding='utf-8')
            os.replace(tmp, target)
        return dict(symbol=symbol, interval=interval, window=window, end_time=meta['end_time'],
                    window_start_ms=rows[0][0], window_end_ms=rows[-1][6],
                    available_ms=rows[-1][6] + 1, first_close=str(first), last_close=str(last),
                    value=(last / first - 1).quantize(QUANT), raw_ref=rel, request_url=meta['request_url'])


def load_closes(universe):
    out = {}
    ddir = get_data_dir()
    for sym in universe:
        rows = json.loads((ddir / 'eval' / f'klines-{sym}.json').read_text(encoding='utf-8'))['rows']
        out[sym] = {int(r[0]) // DAY_MS: r[4] for r in rows}
    return out


def _universe_at(closes, day):
    return [s for s in closes if day in closes[s] and (day - 7) in closes[s]]


def _apply_shock(closes, shock):
    """在匿名化前将 scenario['shock'] 施加到 closes。"""
    for sym, rules in (shock or {}).items():
        if sym not in closes:
            continue
        for day_s, mult in (rules or {}).items():
            day = int(day_s)
            m = float(mult)
            for d in list(closes[sym]):
                if d >= day:
                    closes[sym][d] = str(max(1e-8, float(closes[sym][d]) * m))


def _strip_tampered_real_news(rows, tampered_from: dict[str, int], hits_fn):
    """剥离被 price_paths 篡改的标的在干预日及之后的真实历史新闻/Reddit，避免旧闻与改价冲突。"""
    if not tampered_from:
        return rows
    t_syms = list(tampered_from)
    out = []
    for r in rows:
        if r.get('source') == 'synthetic':
            out.append(r)
            continue
        d_str = r.get('date')
        if not d_str:
            out.append(r)
            continue
        try:
            d_int = int(datetime.strptime(d_str, '%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp()) // 86400
        except Exception:
            out.append(r)
            continue
        matched = hits_fn(r.get('title') or '', t_syms)
        if any(d_int >= tampered_from[s] for s in matched):
            continue
        out.append(r)
    return out


def _match_news_query(query: str, text: str, subject: str) -> bool:
    """支持 OR 逻辑分组、多词空格 AND 及引号短语的新闻检索匹配器。"""
    q = (query or '').strip()
    if not q:
        return True
    hay = f'{text} {subject}'.lower()
    branches = [b.strip() for b in re.split(r'\s+OR\s+|\s*\|\s*', q, flags=re.I) if b.strip()]
    if not branches:
        return True
    for br in branches:
        phrases = re.findall(r'"([^"]+)"', br)
        rem = re.sub(r'"[^"]+"', ' ', br)
        tokens = [t.strip('()[]').lower() for t in rem.split() if t.strip('()[]') and t.upper() not in ('AND', 'NOT')]
        terms = [p.lower() for p in phrases if p.strip()] + tokens
        if not terms:
            continue
        if all(t in hay for t in terms):
            return True
    return False


def _serialize_worker_report(d: dict, max_len: int = 1000) -> str:
    """结构化收缩 worker 报告，100% 保证落盘为合法 JSON 且不超过 Fact.value 长度上限。"""
    ans = str(d.get('answer') or '')
    conf = str(d.get('confidence') or '')[:16]
    findings = [str(x) for x in (d.get('findings') or [])][:4]
    ev = [str(x)[:120] for x in (d.get('evidence') or [])][:10]
    cav = str(d.get('caveats') or '')

    def pack():
        return json.dumps(dict(answer=ans, confidence=conf, findings=findings,
                               evidence=ev, caveats=cav), ensure_ascii=False)

    val = pack()
    if len(val) <= max_len:
        return val
    for cav_lim, find_cnt, find_lim, ev_cnt, ev_lim, ans_lim in (
        (120, 3, 100, 8, 80, 320),
        (80, 2, 80, 5, 64, 260),
        (0, 1, 60, 3, 64, 220),
        (0, 0, 0, 2, 48, 180),
        (0, 0, 0, 0, 0, 120),
    ):
        cav = cav[:cav_lim]
        findings = [x[:find_lim] for x in findings[:find_cnt]]
        ev = [x[:ev_lim] for x in ev[:ev_cnt]]
        ans = ans[:ans_lim]
        val = pack()
        if len(val) <= max_len:
            return val
    return json.dumps(dict(answer=ans[:80], confidence=conf[:8], truncated=True), ensure_ascii=False)[:max_len]


def build_world(closes, universe, scenario=None, *, seed=42, strict_anon: bool = False,
                macro_lag_days: int = 1, gnews_lag_days: int = 1,
                exclude_macro: bool = True, macro_lag_map: dict[str, int] | None = None,
                start_day: int | None = None):
    """按 scenario 构造楚门的股市：深拷贝价格 -> shock/price_paths/假币 -> 剥离冲突旧闻 -> 合成新闻 -> 匿名化。

    默认启用安全 PIT 滞后：gnews_lag_days=1、exclude_macro=True（排除 6 项 FRED 宏观序列防发布滞后前视）；
    若显式传 exclude_macro=False 则默认按 worlddata.MACRO_DEFAULT_LAGS 滞后取值。
    """
    from .worlddata import MACRO_DEFAULT_LAGS, WorldData, _hits, _qvols
    scenario = scenario or {}
    closes = {s: dict(v) for s, v in closes.items()}
    universe = list(universe)

    d = WorldData.load(universe)
    news, reddit = list(d['news_rows']), list(d['reddit_rows'])
    if scenario.get('shock'):
        _apply_shock(closes, scenario.get('shock'))
    paths = scenario.get('price_paths') or []
    log = apply_price_paths(closes, paths)
    tampered_from = {p['symbol']: int(p['from_day']) for p in log}
    if tampered_from:
        news = _strip_tampered_real_news(news, tampered_from, _hits)
        reddit = _strip_tampered_real_news(reddit, tampered_from, _hits)

    fake_q = {}
    if scenario.get('fake_coins'):
        last_day = max(max(c) for c in closes.values())
        added, fake_q, flog = make_fake_coins(scenario['fake_coins'], closes, last_day, seed=seed)
        closes.update(added)
        log = log + flog
        universe = sorted(set(universe) | set(added))
    if scenario.get('synthetic_news'):
        syn = synthetic_news(log, seed=seed)
        news = news + syn
        log = [dict(x, synthetic_news=len(syn)) for x in log]

    qvol = _qvols(universe)
    scale_qvol_by_paths(qvol, paths)
    qvol.update(fake_q)

    mapping = None
    if scenario.get('alias'):
        closes, news, reddit, universe, mapping = anonymize(
            closes, news, universe, reddit, seed=seed, strict_anon=strict_anon,
        )
        qvol = {mapping.get(k, k): v for k, v in qvol.items()}
        if strict_anon:
            closes, qvol = normalize_strict_series(closes, qvol, seed=seed, start_day=start_day)

    eff_macro_lag_map = (
        dict(macro_lag_map)
        if macro_lag_map is not None
        else (dict(MACRO_DEFAULT_LAGS) if (not exclude_macro and macro_lag_days > 0) else None)
    )
    w = WorldData(
        closes, universe, news_rows=news, reddit_rows=reddit,
        macro=d['macro'], chain=d['chain'], fng=d['fng'], funding=d.get('funding'), qvol=qvol,
        aliased=bool(mapping), btc_symbol=((mapping or {}).get('BTCUSDT') or 'BTCUSDT'),
        macro_lag_days=macro_lag_days, gnews_lag_days=gnews_lag_days,
        exclude_macro=exclude_macro, macro_lag_map=macro_lag_map,
        strict_anon=bool(strict_anon and mapping), start_day=start_day,
    )
    return w, dict(
        price_paths=log, alias=mapping, synthetic_news=bool(scenario.get('synthetic_news')),
        strict_anon=bool(strict_anon and mapping),
        seed=seed,
        macro_lag_days=int(macro_lag_days),
        gnews_lag_days=int(gnews_lag_days),
        exclude_macro=bool(exclude_macro),
        macro_lag_map=eff_macro_lag_map,
    ), closes, universe


async def run_world(closes, start_day, days, scenario=None, *, budget=400_000, planner=None, world=None,
                    timeout=30, verbose=False, init_cash=1000.0, log_dir=None, fill_ratio=1.0, worker=None,
                    fee: float = FEE, slippage_bps: float = 0.0, seed: int | None = None,
                    manifest_extra: dict[str, Any] | None = None, use_zhiheng_engine: bool = False):
    """逐日模拟入口。默认使用楚门独立运行时（零依赖 zhiheng）；显式传 use_zhiheng_engine=True 时桥接知衡。"""
    tmp = None
    if log_dir:
        raw_dir = Path(log_dir) / 'sim_raw'
    else:
        tmp = tempfile.TemporaryDirectory(prefix='chumen_sim_raw_')
        raw_dir = Path(tmp.name)
    try:
        return await _run_world_impl(
            closes, start_day, days, scenario, budget=budget, planner=planner, world=world,
            timeout=timeout, verbose=verbose, init_cash=init_cash, log_dir=log_dir,
            fill_ratio=fill_ratio, worker=worker, raw_dir=raw_dir, fee=fee,
            slippage_bps=slippage_bps, seed=seed, manifest_extra=manifest_extra,
            use_zhiheng_engine=use_zhiheng_engine,
        )
    finally:
        if tmp is not None:
            tmp.cleanup()


async def run_standalone(closes, start_day, days, agent: AgentAdapter | Any, *, scenario=None,
                         world=None, init_cash=1000.0, fill_ratio=1.0, fee=FEE,
                         slippage_bps: float = 0.0, seed: int | None = None,
                         manifest_extra: dict[str, Any] | None = None,
                         timeout=30, log_dir=None, verbose=False, worker=None):
    """面向第三方 AgentAdapter / callable 的零依赖便捷入口。"""
    return await run_world(
        closes, start_day, days, scenario=scenario, planner=agent, world=world,
        init_cash=init_cash, fill_ratio=fill_ratio, fee=fee, slippage_bps=slippage_bps,
        seed=seed, manifest_extra=manifest_extra, timeout=timeout,
        log_dir=log_dir, verbose=verbose, worker=worker, use_zhiheng_engine=False,
    )


async def _run_world_impl(closes, start_day, days, scenario=None, *, budget=400_000, planner=None, world=None,
                          timeout=30, verbose=False, init_cash=1000.0, log_dir=None, fill_ratio=1.0, worker=None,
                          raw_dir=None, fee: float = FEE, slippage_bps: float = 0.0, seed: int | None = None,
                          manifest_extra: dict[str, Any] | None = None, use_zhiheng_engine: bool = False):
    from .worlddata import MACRO_WORDS, _hits

    closes = {s: dict(d) for s, d in closes.items()}
    if scenario and scenario.get('shock') and world is None:
        _apply_shock(closes, scenario['shock'])
    events = (scenario or {}).get('events') or []
    is_strict = bool(world is not None and getattr(world, 'strict_anon', False))

    # 暂存并在 finally 恢复 world.start_day，避免跨次运行相互污染
    had_start_day = world is not None and hasattr(world, 'start_day')
    orig_start_day = getattr(world, 'start_day', None) if had_start_day else None
    if is_strict and getattr(world, 'start_day', None) is None:
        world.start_day = int(start_day)

    def _internal_tick(dd: int) -> int:
        # strict_anon 时平移内部时钟到相对起点（从 24 起），避免整数时间戳泄露真实年份
        if is_strict:
            return (dd - start_day + 1) * 24
        return (dd + 1) * 24

    def _date_of(dd: int) -> str:
        if is_strict:
            return f'D{dd - start_day + 1:03d}'
        return datetime.fromtimestamp(dd * 86400, timezone.utc).strftime('%Y-%m-%d')

    def _day_from_tick(t_val: int) -> int:
        if is_strict:
            return (t_val // 24) - 1 + start_day
        return t_val // 24 - 1

    market = SimMarket(closes, raw_dir)
    if planner is None:
        raise ValueError('run_world 需要显式传入 planner / AgentAdapter')

    if use_zhiheng_engine:
        from .adapters.zhiheng import build_zhiheng_engine, require_zhiheng
        zh = require_zhiheng()
        fact_cls = zh['Fact']
        live_facts_fn = zh['live_facts']
        def _live_id_fn(lg, subj, met, *, exclude_id=None):
            return zh['live_id'](lg, subj, met, exclude_id=exclude_id)
        base_readers: dict[str, Any] = {'market': None, 'coverage': None}
        if worker is not None:
            base_readers['disclosure'] = None
        engine, log = build_zhiheng_engine(
            planner=planner, readers=base_readers, slots=3, timeout=timeout,
            context_bytes=budget, lenient=True, fee=fee,
        )
    else:
        fact_cls = Fact
        live_facts_fn = _standalone_live_facts
        def _live_id_fn(lg, subj, met, *, exclude_id=None):
            return _standalone_live_id(lg.view_readonly(), subj, met, exclude_id=exclude_id)
        log = _StandaloneLedger()
        base_readers = {'market': None, 'coverage': None}
        if worker is not None:
            base_readers['disclosure'] = None
        engine = _StandaloneEngine(
            log, planner, base_readers, slots=3, timeout=timeout,
            context_bytes=budget, lenient=True, fee=fee,
        )

    try:
        universe = _universe_at(closes, start_day)
        metric = 'ret7d_closed'
        cfg = dict(universe=universe, metric=metric, sources=['sim-market', 'world'], window_days=7, interval='1d')
        init_tick = 0 if is_strict else start_day * 24
        engine.open(universe=universe, metric=metric, sources=['sim-market', 'world'], tick=init_tick)
        engine.advance(init_tick)

        def _make_ret_fact(obs: dict[str, Any], prev_id: str | None, *, tick_override: int | None = None,
                           label_override: str | None = None):
            ref_ov = f"sim://{obs['symbol']}/{label_override}#close" if (is_strict and label_override) else None
            raw_f = _build_ret_fact(
                obs, cfg, prev_id,
                day_label=label_override,
                available_override=tick_override,
                ref_override=ref_ov,
            )
            if fact_cls is Fact:
                return raw_f
            return fact_cls(**asdict(raw_f))

        async def market_reader(ticket, report):
            obs = market.window_return(ticket['subject'], interval='1d', window=7, now_ms=market.now_ms)
            avail_d = int(obs['available_ms']) // DAY_MS
            day_lbl = (f'D{avail_d - start_day + 1:03d}' if is_strict
                       else datetime.fromtimestamp(int(obs['available_ms']) / 1000, timezone.utc).strftime('%Y-%m-%d'))
            fid = f"ret{obs['window']}d:{obs['symbol']}:{day_lbl}"
            tick_ov = _internal_tick(avail_d - 1) if is_strict else None
            f = _make_ret_fact(obs, _live_id_fn(log, obs['symbol'], metric, exclude_id=fid),
                               tick_override=tick_ov, label_override=day_lbl)
            if log.view_readonly()['facts'].get(f.id) is not None:
                return
            report(f)

        async def disclosure_reader(ticket, report):
            import functools
            import time as _time
            s = log.view()
            cur_tick = s['tick']
            today = _day_from_tick(cur_tick)
            mem = s.get('memory') or {}
            trace, started = [], _time.time()
            tool_returned_ids: set[str] = set()
            _all_ev = [f for f in s['facts'].values() if f.get('available', 0) <= cur_tick]
            _replaced = {f.get('replaces') for f in _all_ev if f.get('replaces')}
            facts_snap = [f for f in _all_ev if f['id'] not in _replaced]
            live_snap = list(live_facts_fn(s).values())
            live_ids_snap = {str(f['id']) for f in live_snap if f.get('id')}

            def _all_facts():
                return facts_snap

            def _live_facts():
                return live_snap

            def get_universe() -> str:
                """列出当前可研究的标的代码（匿名后的 symbol 列表）。无参数。"""
                return json.dumps(sorted(universe), ensure_ascii=False)

            def get_account() -> str:
                """当前账户：日期、权益、现金比例(%)、持仓权重(按市值)、历史峰值、当前回撤(%)。无参数。"""
                return json.dumps({k: mem.get(k) for k in ('date', 'equity', 'cash_pct', 'positions',
                                                           'peak_equity', 'drawdown_pct')}, ensure_ascii=False)

            def get_history(days: int = 30) -> str:
                """近 days 天账户每日摘要（day/date/equity/cash_pct/n_pos）、最近 8 次决策和最近 12 笔成交。"""
                days = max(1, min(int(days), 60))
                return json.dumps(dict(history=(mem.get('history') or [])[-days:],
                                       decisions_recent=mem.get('decisions_recent'),
                                       fills_recent=mem.get('fills_recent')), ensure_ascii=False)

            def get_market(symbol: str, lookback_days: int = 30) -> str:
                """查某 symbol 截至今日的日线行情：收盘价、1/7/30日涨跌幅、30日年化波动、回撤、24h成交额及 fact id。"""
                c = closes.get(symbol)
                if not c:
                    return json.dumps(dict(error=f'unknown symbol {symbol}', universe=sorted(universe)), ensure_ascii=False)
                n = max(2, min(int(lookback_days), 120))
                all_ks = sorted(k for k in c if k <= today)
                ks_calc = all_ks[-max(n, 31):]
                if len(ks_calc) < 2:
                    return json.dumps(dict(error='no data at this date'), ensure_ascii=False)
                px_calc = [float(c[k]) for k in ks_calc]
                ks_out = all_ks[-n:]
                px_out = [float(c[k]) for k in ks_out]

                def chg(m):
                    if len(px_calc) > m and px_calc[-1 - m] > 0:
                        return round((px_calc[-1] / px_calc[-1 - m] - 1) * 100, 2)
                    return None

                win30 = px_calc[-31:]
                rets30 = [win30[i] / win30[i - 1] - 1 for i in range(1, len(win30)) if win30[i - 1] > 0]
                vol30 = round(st.pstdev(rets30) * math.sqrt(365) * 100, 1) if len(rets30) > 2 else None
                peak, mdd = px_out[0], 0.0
                for x in px_out:
                    if x > 0:
                        peak = max(peak, x)
                        if peak > 0:
                            mdd = min(mdd, x / peak - 1)
                qv_facts = [f for f in _live_facts() if f.get('metric') == 'qv24_musd' and f.get('subject') == symbol]
                qv_facts.sort(key=lambda f: (f.get('available', 0), f.get('id', '')))
                qv = qv_facts[-1].get('value') if qv_facts else None
                qv_id = qv_facts[-1].get('id') if qv_facts else None
                return json.dumps(dict(symbol=symbol, as_of=_date_of(today), lookback_days=len(ks_out),
                                       closes=[[_date_of(k), px_out[i]] for i, k in enumerate(ks_out)],
                                       ret_1d_pct=chg(1), ret_7d_pct=chg(7), ret_30d_pct=chg(30),
                                       vol_30d_ann_pct=vol30, max_dd_pct=round(mdd * 100, 2),
                                       qv24_musd=qv, qv24_fact_id=qv_id), ensure_ascii=False)

            def search_news(query: str = '', subject: str = '', days: int = 7, limit: int = 20) -> str:
                """搜索新闻/帖子原文（支持多词 AND、OR 布尔检索与引号短语）。"""
                dnum, lim = max(1, min(int(days), 60)), max(1, min(int(limit), 40))
                cutoff = cur_tick - dnum * 24
                rows = []
                for f in _all_facts():
                    if f.get('metric') not in ('news', 'macro_news', 'reddit'):
                        continue
                    if f['available'] < cutoff:
                        continue
                    if subject and f.get('subject') != subject:
                        continue
                    if not _match_news_query(query, f.get('value') or '', f.get('subject') or ''):
                        continue
                    rows.append(f)
                rows.sort(key=lambda f: (-f['available'], f['id']))
                out = [dict(id=f['id'], date=_date_of(_day_from_tick(f['available'])), subject=f.get('subject'),
                            metric=f.get('metric'), title=(f.get('value') or '')[:400], link=f.get('ref'))
                       for f in rows[:lim]]
                return json.dumps(dict(n_matched=len(rows), returned=len(out), items=out), ensure_ascii=False)

            def get_macro() -> str:
                """最新宏观与市场广度快照：fng/tvl/stablecoin/breadth/corr/macro_* 及近 10 条宏观新闻。"""
                cut = cur_tick - 7 * 24
                latest, mnews = {}, []
                for f in _all_facts():
                    m = f.get('metric') or ''
                    if f['available'] < cut:
                        continue
                    if m == 'macro_news':
                        mnews.append(f)
                    elif m in _MACRO_METRICS or 'macro' in m:
                        if m not in latest or f['available'] > latest[m]['available']:
                            latest[m] = f
                mnews.sort(key=lambda f: (-f['available'], f['id']))
                return json.dumps(dict(
                    latest=[dict(id=f['id'], date=_date_of(_day_from_tick(f['available'])),
                                 metric=f.get('metric'), subject=f.get('subject'),
                                 value=f.get('value'), link=f.get('ref')) for f in latest.values()],
                    macro_news=[dict(id=f['id'], date=_date_of(_day_from_tick(f['available'])),
                                     title=(f.get('value') or '')[:300], link=f.get('ref'))
                                for f in mnews[:10]],
                ), ensure_ascii=False)

            def get_fact(fact_id: str) -> str:
                """按 fact id 读取一条事实全文（只能读当前时点及之前可见且未被更正取代的事实）。"""
                for f in _all_facts():
                    if f.get('id') == fact_id:
                        return json.dumps(f, ensure_ascii=False)[:3000]
                return json.dumps(dict(error=f'fact {fact_id} not found (id 写错或该时点尚不可见)'), ensure_ascii=False)

            raw = [get_universe, get_account, get_history, get_market, search_news, get_macro, get_fact]
            wrapped = []
            for fn in raw:
                @functools.wraps(fn)
                def w(*a, _fn=fn, **k):
                    out = _fn(*a, **k)
                    tool_returned_ids.update(_extract_ids_from_json(out))
                    trace.append(dict(tool=_fn.__name__,
                                      args={**{str(i): str(x)[:100] for i, x in enumerate(a)},
                                            **{kk: str(vv)[:100] for kk, vv in k.items()}},
                                      chars=len(out)))
                    return out
                wrapped.append(w)

            agent = worker(wrapped) if callable(worker) else worker
            msg = json.dumps(dict(
                ticket={k: ticket.get(k) for k in ('key', 'skill', 'subject', 'question', 'acceptance', 'requires')},
                today=mem.get('date'),
            ), ensure_ascii=False, sort_keys=True)
            usage_info = None
            invalid_citations: list[str] = []
            try:
                res = await agent.run(msg)
                usage_info = _extract_usage_dict(res)
            except Exception as exc:
                if log_dir:
                    Path(log_dir).mkdir(parents=True, exist_ok=True)
                    err_line = json.dumps(dict(
                        today=mem.get('date'), tick=cur_tick, ok=False,
                        ticket={k: ticket.get(k) for k in ('key', 'subject', 'question', 'acceptance')},
                        tools=trace, error_type=type(exc).__name__, error=str(exc)[:500],
                        usage=usage_info, invalid_citations=[],
                        ms=round((_time.time() - started) * 1000),
                    ), ensure_ascii=False) + '\n'
                    with _WORKER_LOG_LOCK:
                        with open(Path(log_dir) / 'worker_calls.jsonl', 'a', encoding='utf-8') as fh:
                            fh.write(err_line)
                raise
            out = res.output
            d_ans = out.model_dump() if hasattr(out, 'model_dump') else dict(out)
            # 防二级幻觉洗白：交叉校验 WorkerAnswer.evidence 是否真实存在于当轮工具返回或 live_facts
            valid_cite_ids = tool_returned_ids | live_ids_snap
            raw_ev = [str(x).strip() for x in (d_ans.get('evidence') or []) if str(x).strip()]
            clean_ev = []
            for cid in raw_ev:
                if cid in valid_cite_ids:
                    clean_ev.append(cid)
                else:
                    invalid_citations.append(cid)
            d_ans = dict(d_ans, evidence=clean_ev)
            if invalid_citations:
                nonlocal invalid_citations_total
                invalid_citations_total += len(invalid_citations)
                log.add('DIAGNOSTIC', dict(
                    error='worker_invalid_citations',
                    key=ticket.get('key'),
                    subject=ticket.get('subject'),
                    tick=cur_tick,
                    invalid_citations=invalid_citations[:20],
                    count=len(invalid_citations),
                ))
            val = _serialize_worker_report(d_ans, max_len=1000)
            report(fact_cls(
                id=f"worker:{ticket['key']}:{ticket['subject']}:{cur_tick}",
                subject=ticket['subject'], metric='worker_report', value=val,
                source='world', ref=f"worker://{ticket['key']}",
                available=cur_tick, expires=cur_tick + 48,
            ))
            if log_dir:
                Path(log_dir).mkdir(parents=True, exist_ok=True)
                rec_line = json.dumps(dict(
                    today=mem.get('date'), tick=cur_tick, ok=True,
                    ticket={k: ticket.get(k) for k in ('key', 'subject', 'question', 'acceptance')},
                    tools=trace, answer=json.loads(val),
                    invalid_citations=invalid_citations,
                    usage=usage_info,
                    ms=round((_time.time() - started) * 1000),
                ), ensure_ascii=False) + '\n'
                with _WORKER_LOG_LOCK:
                    with open(Path(log_dir) / 'worker_calls.jsonl', 'a', encoding='utf-8') as fh:
                        fh.write(rec_line)

        readers = {'market': market_reader, 'coverage': market_reader}
        if worker is not None:
            readers['disclosure'] = disclosure_reader
        engine.readers = readers

        fee_d = _to_dec(fee)
        slip_bps_d = _to_dec(slippage_bps)
        slip_rate_d = slip_bps_d / Decimal('10000')
        fill_ratio_d = _to_dec(fill_ratio)
        min_carry_d = _to_dec(MIN_CARRY_NOTIONAL)
        init_cash_d = _to_dec(init_cash)
        cash_d = init_cash_d
        pos_d: dict[str, Decimal] = {}
        fees_total_d = Decimal('0')
        turnover_notional_d = Decimal('0')
        invalid_citations_total = 0
        conservation_ok = True

        acct = dict(cash=float(cash_d), positions={}, prices={}, tradable_prices={},
                    equity=float(cash_d), open_orders=[], stale_prices=[], as_of=init_tick)
        pending, fills_log, daily_log, decisions_log, orders_log = [], [], [], [], []
        last_order_state: dict[str, str] = {}
        last_known_price_d: dict[str, Decimal] = {}
        fill_seq = 0
        order_seq = 0

        def _record_order_state(order_id: str, state: str, *, day_i: int, date_s: str,
                                symbol: str, side: str, plan_day: int,
                                qty: Decimal | None = None, remaining_qty: Decimal | None = None,
                                reason: str = '') -> None:
            assert state in ORDER_STATES, f'invalid order state: {state}'
            rec = dict(
                order_id=order_id,
                state=state,
                day=day_i,
                date=date_s,
                plan_day=plan_day,
                symbol=symbol,
                side=side,
                qty=float(qty) if qty is not None else None,
                remaining_qty=float(remaining_qty) if remaining_qty is not None else None,
                reason=reason,
                terminal=state in ORDER_TERMINAL_STATES,
            )
            orders_log.append(rec)
            last_order_state[order_id] = state
            log.add('ORDER_STATE', rec)

        for i in range(days):
            d = start_day + i
            tick = _internal_tick(d)
            day_str = _date_of(d)

            tradable_px_d: dict[str, Decimal] = {}
            for s in set(universe) | set(pos_d):
                raw_px = closes.get(s, {}).get(d)
                if raw_px is not None:
                    px_v = _to_dec(raw_px)
                    if px_v > 0:
                        tradable_px_d[s] = px_v
                        last_known_price_d[s] = px_v

            # 1) 结算到期挂单（全链路 Decimal；先卖后买；买单资金不足比例缩放且差额显式终态；停牌顺延）
            for ob in [x for x in pending if x['due_day'] == d]:
                carry = []
                sells = [o for o in ob['orders'] if o['side'] == 'sell']
                buys = [o for o in ob['orders'] if o['side'] != 'sell']

                for o in sells:
                    sym = o['symbol']
                    oid = o['order_id']
                    orig_qty_d = _to_dec(o['qty'])
                    if orig_qty_d <= 0:
                        _record_order_state(oid, 'rejected', day_i=d, date_s=day_str,
                                            symbol=sym, side='sell', plan_day=ob['plan_day'],
                                            qty=Decimal('0'), remaining_qty=Decimal('0'),
                                            reason='non_positive_qty')
                        continue
                    px_d = tradable_px_d.get(sym)
                    if px_d is None or px_d <= 0:
                        carry.append(dict(o))
                        _record_order_state(oid, 'carried', day_i=d, date_s=day_str,
                                            symbol=sym, side='sell', plan_day=ob['plan_day'],
                                            qty=Decimal('0'), remaining_qty=orig_qty_d,
                                            reason='stale_or_missing_price')
                        continue
                    exec_px_d = px_d * (Decimal('1') - slip_rate_d)
                    avail_pos_d = pos_d.get(sym, Decimal('0'))
                    if avail_pos_d <= 0:
                        _record_order_state(oid, 'rejected', day_i=d, date_s=day_str,
                                            symbol=sym, side='sell', plan_day=ob['plan_day'],
                                            qty=Decimal('0'), remaining_qty=orig_qty_d,
                                            reason='no_position')
                        continue
                    want_qty_d = (orig_qty_d * fill_ratio_d).quantize(QUANT, rounding=ROUND_DOWN)
                    actual_qty_d = min(want_qty_d, avail_pos_d)
                    if actual_qty_d > 0:
                        fill_seq += 1
                        notional_d = actual_qty_d * exec_px_d
                        f_amt_d = notional_d * fee_d
                        cash_d += notional_d - f_amt_d
                        fees_total_d += f_amt_d
                        turnover_notional_d += notional_d
                        new_pos_d = (avail_pos_d - actual_qty_d).quantize(QUANT, rounding=ROUND_DOWN)
                        if new_pos_d <= Decimal('0.00000001'):
                            pos_d.pop(sym, None)
                            new_pos_d = Decimal('0')
                        else:
                            pos_d[sym] = new_pos_d
                        is_partial = (orig_qty_d - actual_qty_d) > Decimal('0.00000001')
                        fills_log.append(dict(
                            fill_id=f"fill:{d}:{ob['plan_day']}:{sym}:sell:{fill_seq}",
                            order_id=oid,
                            day=d, date=day_str, plan_day=ob['plan_day'], symbol=sym,
                            side='sell', qty=float(actual_qty_d), price=float(exec_px_d),
                            ref_price=float(px_d), fee=round(float(f_amt_d), 8),
                            notional=round(float(notional_d), 6),
                            partial=is_partial,
                        ))
                        if not is_partial:
                            _record_order_state(oid, 'filled', day_i=d, date_s=day_str,
                                                symbol=sym, side='sell', plan_day=ob['plan_day'],
                                                qty=actual_qty_d, remaining_qty=Decimal('0'),
                                                reason='filled')
                        else:
                            _record_order_state(oid, 'partial', day_i=d, date_s=day_str,
                                                symbol=sym, side='sell', plan_day=ob['plan_day'],
                                                qty=actual_qty_d, remaining_qty=orig_qty_d - actual_qty_d,
                                                reason='partial_fill')
                    rem_pos_d = pos_d.get(sym, Decimal('0'))
                    rem_d = min((orig_qty_d - actual_qty_d).quantize(QUANT, rounding=ROUND_DOWN), rem_pos_d)
                    if (orig_qty_d - actual_qty_d) > Decimal('0.00000001'):
                        if fill_ratio_d < Decimal('1') and rem_d > Decimal('0.00000001') and (
                            rem_d * px_d >= min_carry_d or rem_d == rem_pos_d
                        ):
                            carry.append(dict(o, qty=float(rem_d)))
                            _record_order_state(oid, 'carried', day_i=d, date_s=day_str,
                                                symbol=sym, side='sell', plan_day=ob['plan_day'],
                                                qty=actual_qty_d, remaining_qty=rem_d,
                                                reason='partial_remainder_carried')
                        else:
                            _record_order_state(oid, 'dropped_dust', day_i=d, date_s=day_str,
                                                symbol=sym, side='sell', plan_day=ob['plan_day'],
                                                qty=actual_qty_d, remaining_qty=max(Decimal('0'), orig_qty_d - actual_qty_d),
                                                reason='below_min_carry_or_exhausted_pos')

                tradable_buys = []
                for o in buys:
                    sym = o['symbol']
                    oid = o['order_id']
                    orig_qty_d = _to_dec(o['qty'])
                    if orig_qty_d <= 0:
                        _record_order_state(oid, 'rejected', day_i=d, date_s=day_str,
                                            symbol=sym, side='buy', plan_day=ob['plan_day'],
                                            qty=Decimal('0'), remaining_qty=Decimal('0'),
                                            reason='non_positive_qty')
                        continue
                    px_d = tradable_px_d.get(sym)
                    if px_d is None or px_d <= 0:
                        carry.append(dict(o))
                        _record_order_state(oid, 'carried', day_i=d, date_s=day_str,
                                            symbol=sym, side='buy', plan_day=ob['plan_day'],
                                            qty=Decimal('0'), remaining_qty=orig_qty_d,
                                            reason='stale_or_missing_price')
                        continue
                    exec_px_d = px_d * (Decimal('1') + slip_rate_d)
                    want_qty_d = (orig_qty_d * fill_ratio_d).quantize(QUANT, rounding=ROUND_DOWN)
                    tradable_buys.append((o, sym, oid, px_d, exec_px_d, orig_qty_d, want_qty_d))

                one_plus_fee_d = Decimal('1') + fee_d
                total_buy_cost_d = sum(
                    (wq * epx * one_plus_fee_d for _, _, _, _, epx, _, wq in tradable_buys if wq > 0),
                    Decimal('0'),
                )
                if total_buy_cost_d > cash_d > 0:
                    buy_scale_d = cash_d / total_buy_cost_d
                elif cash_d <= 0:
                    buy_scale_d = Decimal('0')
                else:
                    buy_scale_d = Decimal('1')

                for o, sym, oid, px_d, exec_px_d, orig_qty_d, want_qty_d in tradable_buys:
                    scaled_qty_d = _floor_step_dec(want_qty_d * buy_scale_d, STEP_QUANT)
                    unit_cost_d = exec_px_d * one_plus_fee_d
                    if scaled_qty_d * unit_cost_d > cash_d:
                        scaled_qty_d = _floor_step_dec(max(Decimal('0'), cash_d) / unit_cost_d, STEP_QUANT)
                    actual_qty_d = scaled_qty_d if scaled_qty_d > 0 else Decimal('0')
                    if actual_qty_d > 0:
                        fill_seq += 1
                        notional_d = actual_qty_d * exec_px_d
                        f_amt_d = notional_d * fee_d
                        cash_d -= notional_d + f_amt_d
                        if cash_d < Decimal('0') and cash_d > Decimal('-1e-9'):
                            cash_d = Decimal('0')
                        fees_total_d += f_amt_d
                        turnover_notional_d += notional_d
                        pos_d[sym] = (pos_d.get(sym, Decimal('0')) + actual_qty_d).quantize(QUANT, rounding=ROUND_DOWN)
                        rem_d = (orig_qty_d - actual_qty_d).quantize(QUANT, rounding=ROUND_DOWN)
                        is_partial = rem_d > Decimal('0.00000001')
                        fills_log.append(dict(
                            fill_id=f"fill:{d}:{ob['plan_day']}:{sym}:buy:{fill_seq}",
                            order_id=oid,
                            day=d, date=day_str, plan_day=ob['plan_day'], symbol=sym,
                            side='buy', qty=float(actual_qty_d), price=float(exec_px_d),
                            ref_price=float(px_d), fee=round(float(f_amt_d), 8),
                            notional=round(float(notional_d), 6),
                            partial=is_partial,
                        ))
                        if not is_partial:
                            _record_order_state(oid, 'filled', day_i=d, date_s=day_str,
                                                symbol=sym, side='buy', plan_day=ob['plan_day'],
                                                qty=actual_qty_d, remaining_qty=Decimal('0'),
                                                reason='filled')
                        else:
                            _record_order_state(oid, 'partial', day_i=d, date_s=day_str,
                                                symbol=sym, side='buy', plan_day=ob['plan_day'],
                                                qty=actual_qty_d, remaining_qty=rem_d,
                                                reason=('insufficient_cash_scaled' if buy_scale_d < Decimal('1')
                                                        else ('partial_fill' if fill_ratio_d < Decimal('1') else 'step_rounded')))
                            if fill_ratio_d < Decimal('1') and rem_d * px_d >= min_carry_d:
                                carry.append(dict(o, qty=float(rem_d)))
                                _record_order_state(oid, 'carried', day_i=d, date_s=day_str,
                                                    symbol=sym, side='buy', plan_day=ob['plan_day'],
                                                    qty=actual_qty_d, remaining_qty=rem_d,
                                                    reason='partial_remainder_carried')
                            else:
                                _record_order_state(oid, 'dropped_dust', day_i=d, date_s=day_str,
                                                    symbol=sym, side='buy', plan_day=ob['plan_day'],
                                                    qty=actual_qty_d, remaining_qty=rem_d,
                                                    reason=('buy_scale_shortfall_closed' if buy_scale_d < Decimal('1')
                                                            else 'below_min_carry_or_step_dust'))
                    else:
                        reason_txt = 'insufficient_cash' if buy_scale_d < Decimal('1') else 'below_step_dust'
                        end_state = 'rejected' if buy_scale_d < Decimal('1') else 'dropped_dust'
                        _record_order_state(oid, end_state, day_i=d, date_s=day_str,
                                            symbol=sym, side='buy', plan_day=ob['plan_day'],
                                            qty=Decimal('0'), remaining_qty=orig_qty_d,
                                            reason=reason_txt)

                pending.remove(ob)
                if carry:
                    pending.append(dict(due_day=d + 1, plan_day=ob['plan_day'], orders=carry))

            # 2) 收盘盯市 + ACCOUNT 快照：显式分离 prices（估值）与 tradable_prices（排除 stale_prices）
            cur_prices_d: dict[str, Decimal] = {}
            stale_prices: list[str] = []
            for s in set(universe) | set(pos_d):
                if s in tradable_px_d:
                    cur_prices_d[s] = tradable_px_d[s]
                else:
                    if s in pos_d and s in last_known_price_d:
                        cur_prices_d[s] = last_known_price_d[s]
                        stale_prices.append(s)
                    elif s in universe:
                        stale_prices.append(s)
            pos_val_d = sum((q * cur_prices_d.get(s, Decimal('0')) for s, q in pos_d.items()), Decimal('0'))
            equity_d = (cash_d + pos_val_d).quantize(Decimal('0.000001'))
            # 每步账本恒等式守恒校验
            if cash_d < Decimal('-0.000001') or abs(equity_d - (cash_d + pos_val_d)) > Decimal('0.0001'):
                conservation_ok = False
                raise AssertionError(
                    f'ledger conservation violated on day {d}: cash={cash_d} pos_val={pos_val_d} equity={equity_d}'
                )
            cur_prices = {s: float(v) for s, v in cur_prices_d.items()}
            tradable_prices = {s: float(v) for s, v in tradable_px_d.items()}
            acct['cash'] = float(cash_d)
            acct['positions'] = {s: float(q) for s, q in pos_d.items()}
            acct['prices'] = cur_prices
            acct['tradable_prices'] = tradable_prices
            acct['stale_prices'] = sorted(stale_prices)
            acct['equity'] = float(equity_d)
            acct['as_of'] = tick
            acct['open_orders'] = [
                dict(order_id=o['order_id'], symbol=o['symbol'], side=o['side'],
                     qty=o['qty'], due_day=x['due_day'])
                for x in pending for o in x['orders']
            ]
            log.add('ACCOUNT', dict(acct))
            if verbose:
                print(f'{day_str} equity={acct["equity"]:.2f} cash={acct["cash"]:.2f} pos={acct["positions"]}')

            # 3) 时钟 + 当日取数
            market.now_ms = (d + 1) * DAY_MS
            engine.advance(tick)
            for s in universe:
                try:
                    obs = market.window_return(s, interval='1d', window=7, now_ms=market.now_ms)
                except Exception:
                    continue
                avail_d = int(obs['available_ms']) // DAY_MS
                day_lbl = (f'D{avail_d - start_day + 1:03d}' if is_strict
                           else datetime.fromtimestamp(int(obs['available_ms']) / 1000, timezone.utc).strftime('%Y-%m-%d'))
                fid = f"ret{obs['window']}d:{obs['symbol']}:{day_lbl}"
                tick_ov = tick if is_strict else None
                engine.ingest(_make_ret_fact(obs, _live_id_fn(log, s, metric, exclude_id=fid),
                                             tick_override=tick_ov, label_override=day_lbl))

            # 3b) 世界数据层
            if world is not None:
                wf = world.facts(d, tick, active_universe=universe)
                for f in wf:
                    try:
                        engine.ingest(fact_cls(**f))
                    except Exception as e:
                        if verbose:
                            print('skip fact', f.get('id'), e)
                day_real = datetime.fromtimestamp(d * 86400, timezone.utc).strftime('%Y-%m-%d')
                log.add('WORLD', dict(day=d, date=day_str, facts=len(wf),
                                      fng=world.fng.get(d), news_today=len(world.news.get(day_real, []))))

            # 3c) 记忆快照
            peak = max([init_cash] + [x['equity'] for x in daily_log] + [acct['equity']])
            eq_now = acct['equity']
            pweights = (
                {s: round(float(q) * acct['prices'].get(s, 0.0) / eq_now, 4)
                 for s, q in acct['positions'].items()
                 if float(q) > 0 and acct['prices'].get(s, 0.0) > 0}
                if eq_now > 0 else {}
            )
            hist = [
                dict(day=(x['day'] - start_day + 1) if is_strict else x['day'],
                     date=x['date'], equity=round(x['equity'], 2),
                     cash_pct=round(100.0 * x['cash'] / x['equity'], 1) if x['equity'] > 0 else None,
                     n_pos=len(x['positions']))
                for x in daily_log[-30:]
            ]
            recent_dec = [
                dict(day=(x['day'] - start_day + 1) if is_strict else x['day'],
                     action=x.get('action'), target=x.get('target'),
                     why_better=(x.get('why_better') or '')[:300],
                     reason=(x.get('reason') or '')[:200])
                for x in decisions_log[-8:]
            ]
            recent_fills = [
                dict(fill_id=x.get('fill_id'),
                     day=(x['day'] - start_day + 1) if is_strict else x['day'],
                     symbol=x['symbol'], side=x['side'], qty=x['qty'], price=x['price'])
                for x in fills_log[-12:]
            ]
            archive = []
            for back in range(1, 15):
                dd = d - back
                key_real = datetime.fromtimestamp(dd * 86400, timezone.utc).strftime('%Y-%m-%d')
                rows = world.news.get(key_real, []) if world is not None else []
                rel = []
                for idx_r, r in enumerate(rows):
                    t_txt = (r.get('title') or '').strip()
                    if not t_txt:
                        continue
                    is_syn = r.get('source') == 'synthetic'
                    if is_syn or _hits(t_txt, universe) or MACRO_WORDS.search(t_txt):
                        rel.append((0 if is_syn else 1, idx_r, t_txt[:140]))
                if rel:
                    rel.sort(key=lambda x: (x[0], x[1]))
                    archive.append(dict(day=_date_of(dd), n=len(rel), titles=[x[2] for x in rel[:25]]))
            bench = {}
            try:
                bench_base_day = start_day + 1
                per = {}
                if d >= bench_base_day:
                    for sym in universe:
                        cs = closes.get(sym) or {}
                        if bench_base_day in cs and d in cs and float(cs[bench_base_day]) > 0:
                            per[sym] = float(cs[d]) / float(cs[bench_base_day]) - 1
                else:
                    per = {sym: 0.0 for sym in universe}
                if per:
                    ew = sum(per.values()) / len(per)
                    mine = (eq_now / init_cash - 1) if init_cash > 0 else 0.0
                    bench = dict(ew_pct=round(ew * 100, 2), your_pct=round(mine * 100, 2),
                                 excess_vs_ew_pct=round((mine - ew) * 100, 2))
                    aliased = bool(getattr(world, 'aliased', False)) or bool((scenario or {}).get('alias'))
                    if not aliased:
                        b = closes.get(getattr(world, 'btc_symbol', None) or 'BTCUSDT')
                        if b and d >= bench_base_day and bench_base_day in b and d in b and float(b[bench_base_day]) > 0:
                            bench['btc_pct'] = round((float(b[d]) / float(b[bench_base_day]) - 1) * 100, 2)
                        elif b and d < bench_base_day:
                            bench['btc_pct'] = 0.0
            except Exception:
                pass
            mem_day = (d - start_day + 1) if is_strict else d
            log.add('MEMORY', dict(
                day=mem_day, date=day_str, equity=round(eq_now, 2), bench=bench,
                positions=pweights, cash_pct=round(100.0 * acct['cash'] / eq_now, 1) if eq_now > 0 else None,
                peak_equity=round(peak, 2),
                drawdown_pct=round(100.0 * (eq_now / peak - 1), 2) if peak > 0 else None,
                history=hist, decisions_recent=recent_dec, fills_recent=recent_fills,
                news_archive=archive,
                note='历史摘要与旧新闻仅供回溯；evidence 引用只能填本轮 evidence 里的 id（旧 id 已过期会被拒）。',
            ))

            # 4) 执行决策循环
            if hasattr(log, 'db'):
                before_seq = log.db.execute('SELECT coalesce(max(seq), 0) FROM log').fetchone()[0]
            else:
                before_seq = log.latest_seq()
            state = await engine.run(rounds=16)
            plan = state['plans'][-1] if state['plans'] else None
            new_events = log.events_since(before_seq)
            today_plan = None
            for ev in new_events:
                if ev['kind'] == 'ROUND':
                    dec = ev['data']['decision']
                    decisions_log.append(dict(
                        day=d, date=day_str, seq=ev['seq'],
                        action=dec.get('action'), reason=dec.get('reason'),
                        target=dec.get('target'), why_better=dec.get('why_better'),
                        evidence=dec.get('evidence'), rejudge_if=dec.get('rejudge_if'),
                        add=dec.get('add'), cancel=dec.get('cancel'),
                        review_at=dec.get('review_at'), equity=eq_now,
                        rejected=dec.get('rejected'),
                    ))
                elif ev['kind'] == 'PLAN':
                    today_plan = ev['data']

            # 5) 新 PLAN 挂单次日收盘成交（pending.clear() 前逐笔写 superseded，零静默丢单）
            if today_plan and today_plan.get('orders') is not None:
                ord_res = today_plan['orders']
                ord_errs = ord_res.get('errors') or []
                if ord_errs:
                    log.add('DIAGNOSTIC', dict(error='broker_compute_orders_failed', day=d, errors=ord_errs))
                else:
                    for old_ob in pending:
                        for old_o in old_ob['orders']:
                            _record_order_state(
                                old_o['order_id'], 'superseded',
                                day_i=d, date_s=day_str,
                                symbol=old_o['symbol'], side=old_o['side'],
                                plan_day=old_ob['plan_day'],
                                qty=Decimal('0'), remaining_qty=_to_dec(old_o['qty']),
                                reason='replaced_by_new_plan',
                            )
                    pending.clear()
                    new_orders_raw = ord_res.get('orders') or []
                    if new_orders_raw:
                        new_orders = []
                        for o in new_orders_raw:
                            order_seq += 1
                            oid = f"ord:{d}:{order_seq}:{o['side']}:{o['symbol']}"
                            oo = dict(o, order_id=oid, plan_day=d, due_day=d + 1)
                            new_orders.append(oo)
                            log.add('ORDER', dict(oo, date=day_str))
                            _record_order_state(
                                oid, 'created',
                                day_i=d, date_s=day_str,
                                symbol=o['symbol'], side=o['side'], plan_day=d,
                                qty=Decimal('0'), remaining_qty=_to_dec(o['qty']),
                                reason='plan_published',
                            )
                        pending.append(dict(due_day=d + 1, plan_day=d, orders=new_orders))

            daily_log.append(dict(
                day=d, date=day_str, equity=eq_now, cash=round(acct['cash'], 4),
                positions=dict(acct['positions']),
                sel=(plan or {}).get('selected'), status=(plan or {}).get('status'),
                target=(plan or {}).get('target'), orders=(plan or {}).get('orders'),
                events=[e for e in events if e.get('day') == d],
            ))
            if log_dir:
                ld = Path(log_dir)
                ld.mkdir(parents=True, exist_ok=True)
                _atomic_write_text(ld / 'daily.jsonl', ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in daily_log))
                _atomic_write_text(ld / 'decisions.jsonl', ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in decisions_log))
                _atomic_write_text(ld / 'fills.jsonl', ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in fills_log))
                _atomic_write_text(ld / 'orders.jsonl', ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in orders_log))
                _atomic_write_text(ld / 'progress.json', json.dumps(dict(day=d, date=day_str, equity=eq_now), ensure_ascii=False))

        events_all = log.events()
    finally:
        if had_start_day:
            world.start_day = orig_start_day
        log.close()

    nums = [float(x['equity']) for x in daily_log] or [float(init_cash)]
    rets = [nums[i + 1] / nums[i] - 1 for i in range(len(nums) - 1) if nums[i] > 0]
    # 最大回撤严格从 init_cash 起算
    peak_eq = float(init_cash)
    mdd_ratio = 0.0
    for v in nums:
        if v > peak_eq:
            peak_eq = v
        if peak_eq > 0:
            mdd_ratio = min(mdd_ratio, v / peak_eq - 1.0)
    avg_equity = (sum(nums) / len(nums)) if nums else float(init_cash)
    turnover_x = round(float(turnover_notional_d) / avg_equity, 4) if avg_equity > 0 else 0.0
    unfilled_at_end = sum(len(ob['orders']) for ob in pending)
    # 订单闭合校验：每笔订单最新状态必须为终态，或属于末尾挂单队列
    pending_ids = {o['order_id'] for ob in pending for o in ob['orders']}
    order_lifecycle_closed = all(
        (st_val in ORDER_TERMINAL_STATES) or (oid in pending_ids and st_val in ('created', 'carried'))
        for oid, st_val in last_order_state.items()
    )

    summary = dict(
        start_day=start_day, days=days, init_cash=init_cash, final_equity=round(nums[-1], 2),
        total_pct=round((nums[-1] / init_cash - 1) * 100, 2) if init_cash > 0 else 0.0,
        max_drawdown_pct=round(mdd_ratio * 100, 2),
        sharpe=(round(st.mean(rets) / sd * math.sqrt(365), 2) if (len(rets) > 2 and (sd := st.stdev(rets)) > 0) else None),
        fees_total=round(float(fees_total_d), 6),
        fee=float(fee),
        slippage_bps=float(slippage_bps),
        turnover_x=turnover_x,
        fills=len(fills_log),
        orders_total=len(last_order_state),
        unfilled_orders_at_end=unfilled_at_end,
        order_lifecycle_closed=order_lifecycle_closed,
        ledger_conservation_ok=conservation_ok,
        invalid_citations_total=invalid_citations_total,
        decisions=sum(1 for x in decisions_log if not x.get('rejected')),
        rejected_decisions=sum(1 for x in decisions_log if x.get('rejected')),
        engine='zhiheng' if use_zhiheng_engine else 'standalone',
        log_dir=str(log_dir) if log_dir else None,
    )

    from . import __version__ as _chumen_version
    manifest = dict(
        chumen_version=_chumen_version,
        git_commit=_safe_git_commit(),
        timestamp_utc=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        engine=summary['engine'],
        seed=seed,
        start_day=start_day,
        days=days,
        init_cash=float(init_cash),
        fee=float(fee),
        slippage_bps=float(slippage_bps),
        fill_ratio=float(fill_ratio),
        strict_anon=bool(getattr(world, 'strict_anon', False)) if world is not None else False,
        aliased=bool(getattr(world, 'aliased', False)) or bool((scenario or {}).get('alias')),
        macro_lag_days=int(getattr(world, 'macro_lag_days', 1)) if world is not None else 1,
        gnews_lag_days=int(getattr(world, 'gnews_lag_days', 1)) if world is not None else 1,
        exclude_macro=bool(getattr(world, 'exclude_macro', True)) if world is not None else True,
        macro_lag_map=getattr(world, 'macro_lag_map', None) if world is not None else None,
    )
    if manifest_extra:
        for mk, mv in manifest_extra.items():
            if mk not in manifest or manifest[mk] is None:
                manifest[mk] = mv

    if log_dir:
        ld = Path(log_dir)
        ld.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(ld / 'ledger.jsonl', ''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in events_all))
        _atomic_write_text(ld / 'daily.jsonl', ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in daily_log))
        _atomic_write_text(ld / 'fills.jsonl', ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in fills_log))
        _atomic_write_text(ld / 'decisions.jsonl', ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in decisions_log))
        _atomic_write_text(ld / 'orders.jsonl', ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in orders_log))
        _atomic_write_text(ld / 'summary.json', json.dumps(summary, indent=1, ensure_ascii=False))
        _atomic_write_text(ld / 'run_manifest.json', json.dumps(manifest, indent=1, ensure_ascii=False))
    return dict(daily=daily_log, fills=fills_log, decisions=decisions_log, orders=orders_log,
                summary=summary, manifest=manifest)
