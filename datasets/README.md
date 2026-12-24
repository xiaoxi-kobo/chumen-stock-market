# 数据集：两轮 60 天模拟（round1 / round2）

两轮完整可复现的输入数据 + 当时的运行结果，别人可以直接拿去跑规则基线、改 planner 或做题。

| 轮次 | 窗口（UTC 日） | 起始 day | 天数 | 当时结果（AI planner） |
|---|---|---|---|---|
| round1 | 2025-06-04 → 2025-08-02 | 20243 | 60 | 期末 1015.38 · +1.54% · Sharpe 0.44 |
| round2 | 2025-10-15 → 2025-12-13 | 20376 | 60 | 期末 1002.86 · +0.29% · Sharpe 0.30 |

（初始资金 1000，单笔手续费 0.1%，次收盘成交。round1 是旧的 news 驱动 harness，round2 是旧 60 天日常调仓 harness。）

## 目录

```
roundN/
  scenario.json         场景：价格路径注入（price_paths）、伪造币（fake_coins）、合成新闻、匿名化开关
  eval/klines-<SYM>.json  15 个真实币的 1d K 线（币安现货，文件名即真实符号；加场景里的伪造币共 16 个）
  news/
    gnews.jsonl         Google News 标题（date/ts/title/source/link）
    gnews_kw.jsonl      关键词查询的 Google News 标题
    reddit.jsonl       Reddit 帖子（sub/title/score/num_comments/link）
    binance_ann.jsonl  币安公告（catalog/title）
    macro_fred.json    FRED 日度宏观：sp500/nasdaq/vix/us10y/dxy/oil（key=day）
    chain.json         DeFiLlama：tvl / stablecoin（key=day）
    fng.json           恐慌贪婪指数（alternative.me）
    funding.json       资金费率（BTC/ETH）
  run/
    summary.json       那次运行的汇总（去掉了本机路径）
    daily.jsonl / decisions.jsonl / fills.jsonl / interventions.json
    ledger.jsonl.gz    全量账本（事实 / 决策 / 成交，gzip）
```

新闻已按窗口筛选：从 `起始 day - 60` 到 `结束 day + 5`（留了 30 日回看和尾部余量）。
K 线是整段历史，没裁（直接用就能算 ret7d / ret30d / vol30）。

## 怎么跑

数据集目录本身就是一个 `CHUMEN_DATA`（里面是 `eval/` 和 `news/`）：

```bash
git clone https://github.com/xiaoxi-kobo/zhiheng-research.git
git clone https://github.com/xiaoxi-kobo/chumen-stock-market.git
cd chumen-stock-market
pip install -e ../zhiheng-research && pip install -e .

# 用 round2 的数据、round2 的场景，跑规则基线（不花 LLM 额度）
CHUMEN_DATA=datasets/round2 python scripts/run_rule_baselines.py \
  --scenario datasets/round2/scenario.json --start 20376 --days 60 \
  --ai-decisions datasets/round2/run/decisions.jsonl

# 跑 AI planner（要自己设 OPENCODE_GO_API_KEY 等环境变量）
CHUMEN_DATA=datasets/round2 python scripts/run_truman.py \
  --scenario datasets/round2/scenario.json --start 2025-10-15 --days 60 \
  --model deepseek-v4.1-flash --prompt expert_v1
```

跑出来的日志在 `runs/`（已被 .gitignore 忽略），不会弄脏仓库。

## 说明

- **匿名化在运行时做**：`eval/klines-*.json` 和 `run/` 里是真实币名 + 匿名代号（如 `4ERF`=BTC），`worlddata` / `simworld` 会按 `scenario.json` 的 `alias: true` 映射；**别把 `run/` 里的代号跟真实符号对回去后再当「预测」用**，这是模拟世界。
- **只用于测试与复现**，不是投资建议。
- 许可同仓库：[MITNC-1.0](../LICENSE)。

- **macro_fred 日期修正（2026-12-23）**：`news/macro_fred.json` 的日期键原来整体早移 1 天（抓取用了 CST 本地日），已 +1 校正并补齐休市日判断。两轮**当时运行的账本里没有 macro_* 事实**（只有新闻/Reddit + 行情指标），所以 `run/` 的记录不受这次修正影响；用新数据+新代码重跑会得到正确的时点宏观。
