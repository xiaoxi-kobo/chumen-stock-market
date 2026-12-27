"""可选的知衡（zhiheng-research）桥接适配器。

仅在显式启用知衡编排引擎时延迟导入 `zhiheng`，确保 `chumen-stock-market`
在未安装 `zhiheng-research` 的环境中依然 100% 独立可用。
"""
from __future__ import annotations

import importlib.util
from typing import Any


def is_zhiheng_available() -> bool:
    """探测当前环境是否已安装 `zhiheng-research`。"""
    return importlib.util.find_spec('zhiheng') is not None


def require_zhiheng():
    """延迟导入并返回知衡内核关键组件；未安装时抛出清晰安装提示。"""
    if not is_zhiheng_available():
        raise ImportError(
            '此功能需要可选依赖 zhiheng-research，请执行：'
            'pip install "chumen-stock-market[zhiheng]"'
        )
    from zhiheng.context import live_facts
    from zhiheng.contracts import Decision, Fact, Target, Ticket
    from zhiheng.engine import ResearchEngine
    from zhiheng.ledger import Ledger
    from zhiheng.runner import build_fact, _live_id

    live_id = _live_id
    return dict(
        live_facts=live_facts,
        Decision=Decision,
        Fact=Fact,
        Target=Target,
        Ticket=Ticket,
        ResearchEngine=ResearchEngine,
        Ledger=Ledger,
        build_fact=build_fact,
        live_id=live_id,
    )


def wrap_planner_for_zhiheng(planner: Any):
    """将通用 AgentAdapter / 返回 chumen.Decision 的 callable 透明适配为知衡 PlannerProtocol。"""
    import inspect
    from ..protocol import AgentAdapter, Observation, PortfolioSnapshot, coerce_decision

    zh = require_zhiheng()
    ZhDecision = zh['Decision']
    ZhTarget = zh['Target']
    ZhTicket = zh['Ticket']

    async def _adapted(ctx: dict[str, Any]):
        if isinstance(planner, AgentAdapter):
            acct_raw = ctx.get('account') or {}
            acct_snap = PortfolioSnapshot(
                cash=float(acct_raw.get('cash', 0.0)),
                positions=dict(acct_raw.get('positions') or {}),
                prices=dict(acct_raw.get('prices') or {}),
                equity=float(acct_raw.get('equity', 0.0)),
                as_of=int(acct_raw.get('as_of', ctx.get('as_of', 0))),
                open_orders=list(acct_raw.get('open_orders') or []),
                stale_prices=list(acct_raw.get('stale_prices') or []),
                tradable_prices=dict(acct_raw.get('tradable_prices') or {}),
            )
            mem = ctx.get('memory') or {}
            obs = Observation(
                as_of=int(ctx.get('as_of', 0)),
                sim_day=int(mem.get('day', int(ctx.get('as_of', 0)) // 24 - 1)),
                date=str(mem.get('date', '')),
                mandate=dict(ctx.get('mandate') or {}),
                evidence=list(ctx.get('evidence') or []),
                account=acct_snap,
                memory=dict(mem),
                jobs=list(ctx.get('jobs') or []),
                raw_context=ctx,
            )
            res = planner.decide(obs)
        else:
            res = planner(ctx)
        if inspect.isawaitable(res):
            res = await res
        if isinstance(res, ZhDecision):
            return res
        cd = coerce_decision(res)
        return ZhDecision(
            action=cd.action,
            reason=cd.reason,
            add=[
                ZhTicket(key=t.key, skill=t.skill, subject=t.subject,
                         question=t.question, acceptance=t.acceptance, requires=list(t.requires))
                for t in cd.add
            ],
            cancel=list(cd.cancel),
            review_at=cd.review_at,
            target=[ZhTarget(symbol=t.symbol, weight=t.weight) for t in cd.target],
            why_better=cd.why_better,
            evidence=list(cd.evidence),
            rejudge_if=cd.rejudge_if,
        )

    return _adapted


def build_zhiheng_engine(*, planner: Any, readers: dict[str, Any], slots: int = 3,
                         timeout: float = 30.0, context_bytes: int = 400_000,
                         lenient: bool = True, fee: float = 0.001):
    """创建知衡 `ResearchEngine` 与内存 `Ledger` 实例（自动适配通用 AgentAdapter/chumen.Decision）。"""
    zh = require_zhiheng()
    adapted_planner = wrap_planner_for_zhiheng(planner) if planner is not None else None
    log = zh['Ledger']()
    try:
        engine = zh['ResearchEngine'](
            log, adapted_planner, readers,
            slots=slots, timeout=timeout, context_bytes=context_bytes, lenient=lenient, fee=fee,
        )
    except TypeError:
        # 兼容旧版未接收 fee 参数的 ResearchEngine
        engine = zh['ResearchEngine'](
            log, adapted_planner, readers,
            slots=slots, timeout=timeout, context_bytes=context_bytes, lenient=lenient,
        )
    return engine, log


async def run_with_zhiheng(closes, start_day, days, scenario=None, *, budget=400_000, planner=None,
                           world=None, timeout=30, verbose=False, init_cash=1000.0, log_dir=None,
                           fill_ratio=1.0, worker=None, fee=0.001, slippage_bps: float = 0.0,
                           seed: int | None = None):
    """显式使用知衡编排引擎（ResearchEngine + SQLite Ledger）运行楚门逐日模拟。"""
    require_zhiheng()
    from ..simworld import run_world
    return await run_world(
        closes, start_day, days, scenario=scenario, budget=budget, planner=planner,
        world=world, timeout=timeout, verbose=verbose, init_cash=init_cash,
        log_dir=log_dir, fill_ratio=fill_ratio, worker=worker, fee=fee,
        slippage_bps=slippage_bps, seed=seed,
        use_zhiheng_engine=True,
    )
