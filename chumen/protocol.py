"""楚门的股市通用协议（纯标准库，零外部依赖）。

定义与具体 Agent 框架无关的数据原语与 `AgentAdapter` 契约，
使任意第三方 AI Agent、规则策略或知衡（zhiheng-research）都能无耦合接入楚门盲测。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass
from decimal import Decimal, InvalidOperation
import json
import math
from typing import Any, Literal, Protocol, runtime_checkable

Skill = Literal['disclosure', 'market', 'coverage']
SKILLS = frozenset(('disclosure', 'market', 'coverage'))


def encode(value: Any) -> str:
    """规范化 JSON 序列化（UTF-8、键排序、禁止 NaN/Inf）。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


@dataclass(frozen=True)
class Ticket:
    """向只读研究 worker 派发的取证工单。"""
    key: str
    skill: Skill
    subject: str
    question: str
    acceptance: str
    requires: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Target:
    """目标组合单项：weight 为权益占比（0..1）。"""
    symbol: str
    weight: float


@dataclass(frozen=True)
class Decision:
    """Agent 在单个决策轮次的标准化输出。

    - action='publish' + target=[] 表示显式清仓（全现金）
    - action='wait' 表示维持现有持仓不动
    - action='work' 表示派发/取消研究工单
    """
    action: Literal['work', 'wait', 'publish']
    reason: str
    add: list[Ticket] = field(default_factory=list)
    cancel: list[str] = field(default_factory=list)
    review_at: int | None = None
    target: list[Target] = field(default_factory=list)
    why_better: str = ''
    evidence: list[str] = field(default_factory=list)
    rejudge_if: str = ''


@dataclass(frozen=True)
class Fact:
    """时点可见事实记录（subject='MARKET' 表示全市场事实）。"""
    id: str
    subject: str
    metric: str
    value: str
    source: str
    ref: str
    available: int
    expires: int | None = None
    replaces: str | None = None

    def validate(self, cfg: dict[str, Any]) -> None:
        if (self.subject not in cfg['universe'] and self.subject != 'MARKET') or self.source not in cfg['sources']:
            raise ValueError('fact outside mandate')
        if self.subject == 'MARKET' and self.metric == cfg['metric']:
            raise ValueError('MARKET cannot hold ranking metric')
        for s in (self.id, self.metric, self.value, self.source, self.ref):
            if not isinstance(s, str) or not s.strip() or len(s) > 1024:
                raise ValueError('invalid fact field')
        if self.replaces is not None and (
            not isinstance(self.replaces, str) or not self.replaces.strip() or len(self.replaces) > 1024
        ):
            raise ValueError('invalid replaces field')
        if type(self.available) is not int or (
            self.expires is not None and (type(self.expires) is not int or self.expires <= self.available)
        ):
            raise ValueError('invalid evidence time interval')
        if self.metric == cfg['metric']:
            try:
                val = Decimal(self.value)
                if not val.is_finite() or not math.isfinite(float(val)):
                    raise ValueError('nonfinite metric')
            except (InvalidOperation, OverflowError) as exc:
                raise ValueError('invalid comparable metric') from exc


@dataclass(frozen=True)
class PortfolioSnapshot:
    """账户时点快照。"""
    cash: float
    positions: dict[str, float]
    prices: dict[str, float]
    equity: float
    as_of: int
    open_orders: list[dict[str, Any]] = field(default_factory=list)
    stale_prices: list[str] = field(default_factory=list)
    tradable_prices: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Fill:
    """模拟成交回执。"""
    fill_id: str
    day: int
    date: str
    plan_day: int
    symbol: str
    side: Literal['buy', 'sell']
    qty: float
    price: float
    fee: float
    partial: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Observation:
    """传给通用 AgentAdapter 的单轮环境观测对象。"""
    as_of: int
    sim_day: int
    date: str
    mandate: dict[str, Any]
    evidence: list[dict[str, Any]]
    account: PortfolioSnapshot
    memory: dict[str, Any] = field(default_factory=dict)
    jobs: list[dict[str, Any]] = field(default_factory=list)
    raw_context: dict[str, Any] = field(default_factory=dict)

    def to_context(self) -> dict[str, Any]:
        """转为兼容现有 planner 字典协议的 context dict。"""
        if self.raw_context:
            return dict(self.raw_context)
        return dict(
            as_of=self.as_of,
            sim_day=self.sim_day,
            date=self.date,
            mandate=self.mandate,
            evidence=self.evidence,
            account=self.account.to_dict(),
            memory=self.memory,
            jobs=self.jobs,
        )


@runtime_checkable
class AgentAdapter(Protocol):
    """第三方 Agent 接入楚门的通用适配协议。

    实现 `decide(obs)` 方法即可（同步或异步均可）。
    """

    def decide(self, observation: Observation) -> Any: ...


def coerce_decision(raw: Any) -> Decision:
    """将 Decision（含 duck-typed 外部 dataclass）或 dict 规整为 `chumen.protocol.Decision`。"""
    if isinstance(raw, Decision):
        return raw
    if isinstance(raw, dict):
        data = dict(raw)
    elif is_dataclass(raw) and not isinstance(raw, type):
        data = asdict(raw)
    else:
        raise ValueError(f'invalid decision type: {type(raw).__name__}')

    add_items = []
    for item in (data.get('add') or []):
        if isinstance(item, Ticket):
            add_items.append(item)
        elif isinstance(item, dict):
            add_items.append(Ticket(
                key=item['key'],
                skill=item['skill'],
                subject=item['subject'],
                question=item['question'],
                acceptance=item['acceptance'],
                requires=list(item.get('requires') or []),
            ))
        else:
            add_items.append(Ticket(
                key=getattr(item, 'key'),
                skill=getattr(item, 'skill'),
                subject=getattr(item, 'subject'),
                question=getattr(item, 'question'),
                acceptance=getattr(item, 'acceptance'),
                requires=list(getattr(item, 'requires', ()) or []),
            ))

    tg_items = []
    for item in (data.get('target') or []):
        if isinstance(item, Target):
            tg_items.append(item)
        elif isinstance(item, dict):
            tg_items.append(Target(symbol=item['symbol'], weight=item['weight']))
        else:
            tg_items.append(Target(symbol=getattr(item, 'symbol'), weight=getattr(item, 'weight')))

    return Decision(
        action=data.get('action'),
        reason=data.get('reason'),
        add=add_items,
        cancel=list(data.get('cancel') or []),
        review_at=data.get('review_at'),
        target=tg_items,
        why_better=data.get('why_better', ''),
        evidence=list(data.get('evidence') or []),
        rejudge_if=data.get('rejudge_if', ''),
    )


def decision_to_dict(d: Decision | Any) -> dict[str, Any]:
    """将 Decision（含兼容 duck-typed 对象）转为纯字典。"""
    if isinstance(d, dict):
        return dict(d)
    if is_dataclass(d) and not isinstance(d, type):
        return asdict(d)
    return asdict(coerce_decision(d))
