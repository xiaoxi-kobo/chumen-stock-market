"""楚门的股市（Chumen Stock Market）：独立通用 AI 模拟市场回测与评测框架。

默认零外部必选依赖，可评测任意第三方 Agent（实现 `AgentAdapter` 或普通 callable）；
安装可选依赖 `chumen-stock-market[zhiheng]` 后可联合驱动 `zhiheng-research` 编排内核。
"""
from .benchmarks import (
    BenchmarkConfig,
    format_benchmark_table,
    load_closes_from_dir,
    run_benchmarks,
)
from .broker import compute_orders
from .interventions import (
    AMBIGUOUS_TICKERS,
    anonymize,
    apply_price_paths,
    make_fake_coins,
    normalize_strict_series,
    strict_sanitize_text,
    synthetic_news,
)
from .judge import (
    DEFAULT_GRADUATION_THRESHOLDS,
    REQUIRED_MANIFEST_KEYS,
    evaluate_graduation,
    verify_run,
)
from .protocol import (
    AgentAdapter,
    Decision,
    Fact,
    Fill,
    Observation,
    PortfolioSnapshot,
    Target,
    Ticket,
    encode,
)
from .simworld import (
    DAY_MS,
    FEE,
    SimMarket,
    build_world,
    get_data_dir,
    load_closes,
    run_standalone,
    run_world,
)
from .worlddata import MACRO_DEFAULT_LAGS, WorldData

__version__ = '0.2.0'

__all__ = [
    '__version__',
    # 协议与通用适配契约
    'AgentAdapter',
    'Decision',
    'Fact',
    'Fill',
    'Observation',
    'PortfolioSnapshot',
    'Target',
    'Ticket',
    'encode',
    # 独立算单与模拟运行时
    'compute_orders',
    'DAY_MS',
    'FEE',
    'MACRO_DEFAULT_LAGS',
    'SimMarket',
    'WorldData',
    'build_world',
    'get_data_dir',
    'load_closes',
    'run_standalone',
    'run_world',
    # 纯规则基准库与无总分裁判
    'BenchmarkConfig',
    'DEFAULT_GRADUATION_THRESHOLDS',
    'REQUIRED_MANIFEST_KEYS',
    'evaluate_graduation',
    'format_benchmark_table',
    'load_closes_from_dir',
    'run_benchmarks',
    'verify_run',
    # 干预与匿名化
    'AMBIGUOUS_TICKERS',
    'anonymize',
    'apply_price_paths',
    'make_fake_coins',
    'normalize_strict_series',
    'strict_sanitize_text',
    'synthetic_news',
]
