English | [中文](README.zh.md)

> Detailed docs under `docs/` are currently written in Chinese.

# Chumen's Stock Market (楚门的股市)

**A simulated backtesting framework that turns the market into "The Truman Show": coins are anonymized, price paths and matching news are injected, fake coins are added — then the AI decides every day for itself what to buy, how much, and whether to trade. Every decision, fact, task ticket, fill and rationale is recorded in a replayable ledger.**

> Companion project: **Zhiheng · autonomous investment research engine** (decision kernel / fact snapshots / ledger / LLM planner) → <https://github.com/xiaoxi-kobo/zhiheng-research>.
> This repository contains only the generic core for **simulated market experiments**: world construction, interventions, anonymization, point-in-time discipline, AI planner driving and rule baselines. Personal data, API keys and real positions are not included.

Research prototype — **not investment advice**, and no strategy recommendation. The sample is just 16 coins / 60 trading days; every number below is an experiment record, not a promised return.

## Why "Truman"

Testing an AI directly on real 2024–2026 history has two fatal problems: the model may remember what happened (open book); and knowing afterwards which coin went up, one unconsciously writes the answer into the prompt or scenario. This framework's approach:

1. **Truncated history**: the world only exposes candles up to `close[d]`; the decision is made after the tick `d` close and orders fill at the next close (0.1% fee).
2. **Anonymization**: 15 real coins + 1 fake coin → codes (e.g. `4ERF`=BTC, `KHVM`=KRONO, `PCF5`=BNB); coin names in news headlines are replaced too.
3. **Scenario injection** (`scenarios/*.json`): on chosen dates, inject price paths (pumps/crashes), same-direction synthetic news and a random walk for the fake coin; ground truth lands in the run directory's `interventions.json` (the planner cannot see it).
4. **Point-in-time discipline**: a `Fact` only contains information with `available_ms <= tick`; the worker's read-only tools only see closes with `day <= today` and facts visible at the time.
5. **All-AI decisions**: each wake-up, the model decides between "keep actual positions" and giving target portfolio weights; **whether to rebalance is not decided by a fixed weekly schedule in code**.
6. **Audit trail**: `ledger.jsonl` (facts/decisions/fills/rejections), `decisions.jsonl`, `daily.jsonl`, `fills.jsonl`, `worker_calls.jsonl`, `summary.json`.

## Protocol essentials (engine semantics, not prompt self-discipline)

- `Decision.action`: `publish` (give target weights, rebalance next day) / `work` (open a research ticket so a general worker gathers evidence) / `wait` (keep actual positions, no new orders).
- `publish.target`: each entry 0..1, total ≤ 1, remainder is cash; an empty list = intentional liquidation. **No quantities** — the execution layer computes quantities from the account snapshot.
- `why_better`: the most important change versus current positions and why it is worth the fee; `rejudge_if`: the next observable condition that could flip the call.
- The engine has regression tests locking the `wait` semantics: after a price change, if the AI explicitly keeps actual positions → **0 new orders** (see `WaitSemanticsTests` in `zhiheng-research`).
- `--review-every N`: on non-review days it automatically `wait`s (no model call); but **major event days** preset by the scenario (start of a price path / start of the fake coin) force an early wake-up and write `wake_reason` into the context.

## Layout

```
chumen/                 simworld.py (world + daily loop), worlddata.py (news/macro/market data loading), interventions.py (anonymization / fake coin / synthetic news / path injection)
scripts/
  run_truman.py         run one simulation round (AI planner; optional --prompt / --review-every / --no-worker)
  run_rule_baselines.py rule baselines: top7_daily and top7_exposure_matched (same world / same timing / same fees)
scenarios/              round1 / round2 / demo_interventions (anonymization maps, paths, fake coins, synthetic news)
datasets/               full input data for round1 / round2 (candles + news + scenarios + that run's logs), point CHUMEN_DATA at it
configs/                example 16-coin universe
docs/                   truman-world / round1 / round2 / round3 / round3 analysis / brief for experts / engine upgrade notes
```

## Quick start

```bash
# 1) put both repositories under the same parent directory
git clone https://github.com/xiaoxi-kobo/zhiheng-research.git
git clone https://github.com/xiaoxi-kobo/chumen-stock-market.git
cd chumen-stock-market

# 2) install (model layer optional; AI planner needs pydantic-ai)
pip install -e ../zhiheng-research[model]
pip install -e .

# 3) data: $CHUMEN_DATA defaults to ./data
#   eval/klines-<SYM>.json  <- zhiheng-research/scripts/fetch_binance_klines_all.py
#   news/{gnews.jsonl, reddit.jsonl, binance_ann.jsonl, macro_fred.json, chain.json, fng.json}
#   fetched by zhiheng-research/scripts/fetch_binance_klines_all.py and fetch_*.py
export CHUMEN_DATA=../zhiheng-research/data

# 4) rule baselines only (no LLM spend, takes tens of seconds)
python scripts/run_rule_baselines.py --scenario scenarios/round2.json --start 20376 --days 60

# 5) run AI (consumes model quota; key via environment only)
export OPENCODE_GO_API_KEY=***
python scripts/run_truman.py --days 60 --scenario scenarios/round2.json --start 2025-10-15 \
  --model deepseek-v4.1-flash --prompt expert_v1
```

Extra `run_truman.py` flags: `--review-every N` (periodic review + major-event wake-up), `--no-worker` (disable worker), `--base-url` (another OpenAI-compatible endpoint).

## Experimental results (2026-12-18, same 60-day / 16-coin window, initial 1000)

| Run | Final | Return | Sharpe | Max drawdown | Notes |
|---|---|---|---|---|---|
| Equal-weight 16 coins | — | −4.9% | — | — | round2/3 same window |
| BTC buy & hold | — | −18.5% | — | — | same |
| round1 (2025-06-04, 60 days) | 1015.38 | +1.54% | 0.44 | −16.35% | all-AI decisions, news-driven |
| round2 (old harness) | 1002.86 | +0.29% | 0.30 | −17.26% | daily rebalancing for 60 days, mean weight sum 0.75 |
| round3 (plan-worker + memory + soft discipline) | 974.93 | −2.51% | −0.63 | −8.13% | 64 decisions, mean weight sum 0.33, cash 66.5% |
| rule top7_daily | 1165.98 | +16.60% | 1.98 | −15.08% | buy the top 7 by 7-day momentum equally every day, fully invested, 239 fills |
| rule top7_exposure_matched | 1072.81 | +7.28% | 2.15 | −4.22% | same coin selection as top7, but total exposure = round3 AI's target weight sum that day |

**round3 attribution (see `docs/truman-round3-analysis.md`)**: the AI was overly conservative (mean target weight sum 0.33, max single coin 0.18, cash 66.5%) plus sell-price anchoring / liquidity veto, so after selling it missed KHVM (+181.9% over the range) and the undervalued K94C (+92.6%); with the same exposure the rule top7 made +7.28% → the shortfall is selection/holding behaviour, not the market. Only one window and prompts were not frozen; this is not a verdict that "AI can't do it" — it is a control group on the dev set.

5-day smoke (2026-12-18, protocol behaviour only, not returns): `anti_conservative_v1` ended at 1016.37 (+1.64%, exposure 0.80/0.79/0.85); `expert_v1` ended at 1007.57 (+0.76%, exposure 0.47→0.55, `publish` all 5 days).

## Two controlled comparisons: weights vs stock selection

Each run directory generates `ablation.json` automatically when it finishes (`scripts/ablation_report.py`; reads the ledger only, makes no model calls):

- **W-test (fix holdings, judge weights)**: the basket is fixed to the AI's picks and total position W is unchanged; only the AI's weights are replaced by equal weight.
- **S-test (fix equal weight, judge selection)**: both sides are equal-weighted and total position W is unchanged; the AI's basket vs. the top-n by 7-day return from the same pool (n = number of AI coins).

| Window | AI as-is | Same basket, equal weight | 7-day rank, equal weight | W-test (AI weights − equal) | S-test (AI − 7-day rank) |
|---|---|---|---|---|---|
| R4b 2025-10-15→12-13 | 959.37 | 1012.78 | 1107.01 | −53.41 | −94.23 |
| fresh2 2025-08-05→10-03 | 1210.05 | 1283.63 | 1285.15 | −73.58 | −1.52 |

In both windows the AI's weighting was worse than equal weight; its stock selection also failed to beat the 7-day ranking (clearly behind in R4b, a tie in fresh2). Details in `docs/ablation.md`.

## Known limits and honest disclosure

- 16 coins, 60 trading days = a development set; nothing here is statistically significant, and another window/seed may look completely different.
- Free models are not usable (the OpenCode free catalog already returns `FreeUsageLimitError`); experiments consume subscription quota.
- Data comes from public endpoints plus a local cache; `klines` fetches "currently listed pairs" and **excludes delisted coins** (survivorship bias); a formal evaluation needs delisted history.
- Results depend on model version and prompt; the `prompts/` used here live in `zhiheng-research`, and editing prompts changes behaviour.
- The "major events" of `--review-every` are currently the preset scenario path starts — a proxy inside the Truman world; real-deployment major-event detection is not implemented.
- Not implemented: real broker execution, full order-book models with slippage/partial fills, funding rates.

## License

MIT + NO CLAUDE (MITNC-1.0) — MIT-style permissions, with Anthropic and its affiliates (Claude, Claude Code, ClaudeBot, etc.) excluded as Excluded Parties. See [LICENSE](LICENSE).
