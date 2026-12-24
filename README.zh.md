中文 | [English](README.md)

# 楚门的股市（Chumen's Stock Market）

**一个把市场做成「楚门的世界」的模拟回测框架：币名匿名化、注入价格路径与同向新闻、加入伪造币，然后让 AI 每天自己决定——买什么、买多少、是否交易。所有决策、事实、工单、成交、理由全部落账可回放。**

> 配套项目：**知衡 · 自主投研引擎**（决策内核 / 事实快照 / 账本 / LLM planner）→ <https://github.com/xiaoxi-kobo/zhiheng-research>。
> 本仓库只放**模拟市场实验**相关的通用核心：环境构造、干预、匿名化、时点纪律、AI planner 驱动、规则基线。个人数据、API key、真实持仓均不在仓库里。

研究原型，**不是投资建议**，也不构成任何策略推介。样本只有 16 个币 / 60 个交易日；下文所有数字都是实验记录，不是可承诺的收益。

## 为什么需要「楚门」

直接拿 2024–2026 的真实历史考 AI 有两个致命问题：模型可能记得发生过什么（开卷）；以及你事后知道哪个币会涨，会不自觉把答案写进提示词或场景。这个框架的做法：

1. **截断历史**：世界只给你 `close[d]` 及之前的 K 线；decision 在 tick `d` 收盘后做出，单在次日收盘成交（含 0.1% 手续费）。
2. **匿名化**：15 个真实币 + 1 个伪造币 → 代号（如 `4ERF`=BTC、`KHVM`=KRONO、`PCF5`=BNB）；新闻标题里的币名同步替换。
3. **场景注入**（`scenarios/*.json`）：在指定日注入价格路径（暴涨/暴跌）、同向合成新闻、伪造币随机游走；ground truth 落在 run 目录的 `interventions.json`（planner 看不到）。
4. **时点纪律**：`Fact` 只包含 `available_ms <= tick` 的信息；worker 的只读工具也只取 `day <= today` 的收盘价与当时可见的 facts。
5. **全 AI 决策**：每次唤醒由模型判断「保持实际持仓」还是给出目标组合权重；**是否调仓不是程序按周决定**。
6. **留痕**：`ledger.jsonl`（事实/决策/成交/拒收）、`decisions.jsonl`、`daily.jsonl`、`fills.jsonl`、`worker_calls.jsonl`、`summary.json`。

## 协议要点（都是引擎语义，不靠提示词自觉）

- `Decision.action`：`publish`（给出目标权重，次日再平衡）/ `work`（开研究工单让通用 worker 去找证据）/ `wait`（保持实际持仓，不出新订单）。
- `publish.target`：每项 0..1，总和 ≤ 1，余额为现金；空列表 = 有意清仓。**不给数量**，数量由执行层按账户快照算。
- `why_better`：相对现仓最重要的变化、为什么值得付手续费；`rejudge_if`：下一个能改判的可观察条件。
- 引擎侧有回归测试锁住 `wait` 语义：价格已变、AI 明确维持实际持仓 → **0 新订单**（见 `zhiheng-research` 的 `WaitSemanticsTests`）。
- `--review-every N`：非复核日自动 `wait`（不调用模型）；但 scenario 预设的**重大事件日**（价格路径起点/伪造币起点）强制提前唤醒，并在 context 写入 `wake_reason`。

## 目录

```
chumen/                 simworld.py（世界+逐日循环）、worlddata.py（新闻/宏观/行情数据装载）、interventions.py（匿名化/伪造币/合成新闻/路径注入）
scripts/
  run_truman.py         跑一轮模拟（AI planner；可选 --prompt / --review-every / --no-worker）
  run_rule_baselines.py 规则基线：top7_daily 与 top7_exposure_matched（同世界/同时点/同费用）
scenarios/              round1 / round2 / demo_interventions（匿名映射、路径、伪造币、合成新闻）
datasets/               round1 / round2 的完整输入数据（K 线 + 新闻 + 场景 + 那次运行的日志），可用 CHUMEN_DATA 直接指向
configs/                16 币 universe 示例
docs/                   truman-world / round1 / round2 / round3 / round3 分析 / 给专家的简报 / 引擎升级说明
```

## 快速开始

```bash
# 1) 两个仓库放同一父目录
git clone https://github.com/xiaoxi-kobo/zhiheng-research.git
git clone https://github.com/xiaoxi-kobo/chumen-stock-market.git
cd chumen-stock-market

# 2) 安装（模型层可选；AI planner 需要 pydantic-ai）
pip install -e ../zhiheng-research[model]
pip install -e .

# 3) 数据：$CHUMEN_DATA 默认 ./data
#   eval/klines-<SYM>.json  ← zhiheng-research/scripts/fetch_binance_klines_all.py
#   news/{gnews.jsonl, reddit.jsonl, binance_ann.jsonl, macro_fred.json, chain.json, fng.json}
#   由 zhiheng-research/scripts/fetch_binance_klines_all.py 与 fetch_*.py 抓取
export CHUMEN_DATA=../zhiheng-research/data

# 4) 只算规则基线（不花 LLM 额度，几十秒）
python scripts/run_rule_baselines.py --scenario scenarios/round2.json --start 20376 --days 60

# 5) 跑 AI（会消耗模型额度；key 只走环境变量）
export OPENCODE_GO_API_KEY=***
python scripts/run_truman.py --days 60 --scenario scenarios/round2.json --start 2025-10-15 \
  --model deepseek-v4.1-flash --prompt expert_v1
```

`run_truman.py` 额外参数：`--review-every N`（定期复核+重大事件唤醒）、`--no-worker`（关掉 worker）、`--base-url`（其他 OpenAI 兼容端点）。

## 实验结果（2026-12-18，同一 60 天 / 16 币窗口，初始 1000）

| 运行 | 期末 | 收益 | Sharpe | 最大回撤 | 说明 |
|---|---|---|---|---|---|
| 等权 16 币 | — | −4.9% | — | — | round2/3 同窗口 |
| BTC 买入持有 | — | −18.5% | — | — | 同上 |
| round1（2025-06-04，60 天） | 1015.38 | +1.54% | 0.44 | −16.35% | 全 AI 决策，新闻为主 |
| round2（旧 harness） | 1002.86 | +0.29% | 0.30 | −17.26% | 60 天日常调仓，权重和均值 0.75 |
| round3（plan-worker + 记忆 + 软纪律） | 974.93 | −2.51% | −0.63 | −8.13% | 64 决策，权重和均值 0.33，现金 66.5% |
| 规则 top7_daily | 1165.98 | +16.60% | 1.98 | −15.08% | 每天买 7 日动量前 7 等权满仓，239 笔成交 |
| 规则 top7_exposure_matched | 1072.81 | +7.28% | 2.15 | −4.22% | 选币同 top7，但总敞口 = round3 AI 当天目标权重和 |

**round3 归因（详见 `docs/truman-round3-analysis.md`）**：AI 过度保守（目标权重和均值 0.33，单币最高 0.18，现金 66.5%）+ 卖价锚定/流动性否决，导致卖掉后的 KHVM（区间 +181.9%）与低估的 K94C（+92.6%）都没吃住；同敞口下规则 top7 跑出 +7.28% → 差的是「选币/持仓行为」，不是市场。窗口仅一段，提示词也未冻结，不能当作「AI 不行」的定论；它是开发集上的对照组。

5 天 smoke（2026-12-18，只验证协议行为，不看收益）：`anti_conservative_v1` 期末 1016.37（+1.64%，敞口 0.80/0.79/0.85）；`expert_v1` 期末 1007.57（+0.76%，敞口 0.47→0.55，5 天全 publish）。

## 两次受控对照：权重 vs 选股

每个 run 目录跑完自动生成 `ablation.json`（`scripts/ablation_report.py`，只读账本、不调模型）：

- **W-test（固定持仓看权重）**：名单固定为 AI 选的币、总仓位 W 不变，只把 AI 权重换成等权。
- **S-test（固定等权看选股）**：两边等权、总仓位 W 不变，AI 名单 vs 同池 7 日涨幅前 n 名（n 同 AI 币数）。

| 窗口 | AI 原始 | 同名单等权 | 七日排名等权 | W-test（AI权重−等权） | S-test（AI−七日排名） |
|---|---|---|---|---|---|
| R4b 2025-10-15→12-13 | 959.37 | 1012.78 | 1107.01 | −53.41 | −94.23 |
| fresh2 2025-08-05→10-03 | 1210.05 | 1283.63 | 1285.15 | −73.58 | −1.52 |

两个窗口里 AI 的权重分配都不如等权；选股也都没跑赢七日排名（R4b 明显落后，fresh2 打平）。细节见 `docs/ablation.md`。

## 已知边界与诚实声明

- 16 个币、60 个交易日 = 开发集；没有任何统计显著性可言，换窗口/换种子可能完全不同。
- 免费模型不可用（OpenCode 免费目录已报 `FreeUsageLimitError`），实验消耗订阅额度。
- 数据来自公开接口 + 本地缓存；`klines` 抓的是「当前上市交易对」，**不含已退市币**（幸存者偏差）；做正式评测需补退市历史。
- 结果依赖模型版本与提示词；本仓库的 `prompts/` 在 `zhiheng-research` 里，改提示词会改变行为。
- `--review-every` 的「重大事件」目前按场景预设的路径起点认定，是楚门环境内的代理指标；真实部署的重大事件判定尚未实现。
- 未实现：真实券商执行、滑点/部分成交的完整订单簿模型、资金费率。

## License

MIT + NO CLAUDE (MITNC-1.0) — MIT-style permissions, with Anthropic and its affiliates (Claude, Claude Code, ClaudeBot, etc.) excluded as Excluded Parties. See [LICENSE](LICENSE).
