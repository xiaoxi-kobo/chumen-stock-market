"""楚门的股市的干预层：改价格路径 + 配套人造新闻 + 可选匿名化（防 AI 靠记忆认出真币）。

用法示例（scenario dict）：
  {"price_paths": [{"symbol": "ETHUSDT", "day": 20250, "levels": [1.0, 1.15, 1.35, 1.6, 1.5, 1.45, 1.2]},
                   {"symbol": "SOLUSDT", "day": 20250, "levels": [1.0, 0.85, 0.7, 0.55]}],
   "synthetic_news": true,
   "alias": true}

levels 是相对原始收盘价的“水平倍数”，从 day 开始逐日套用；超出 levels 长度的部分沿用最后一个倍数。
synthetic_news 会按每条 price_path 的方向与幅度自动生成 1-3 条配套标题（模板 + 确定性随机）。
alias=True 把币名换成随机代码（如 X7Q2USDT），并把新闻/Reddit 标题、链接、版块名里的真名、交易对与生态强指纹
做单遍原子脱敏，避免 AI 用记忆作弊或误伤普通英文词。
"""
from __future__ import annotations

import math
import random
import re
from hashlib import sha1

# 合成新闻模板统一用英文：真实新闻源以英文为主，中文模板会让 AI 一眼识破这是人工干预
PUMP_TEMPLATES = [
    '{name} announces partnership with major payments provider, market expects improved liquidity',
    '{name} on-chain data shows large outflows from exchanges, 24h net inflow hits monthly high',
    '{name} ecosystem project closes new funding round as community sentiment improves',
    '{name} foundation delays token unlock, short-horizon selling pressure expected to ease',
    '{name} testnet upgrade nears launch as active addresses rise for three straight days',
]
DUMP_TEMPLATES = [
    '{name} flagged by security researchers over contract vulnerability, exchanges pause deposits',
    '{name} team wallet moves large token balance to exchange, traders fear heavy selling',
    '{name} core contributor announces departure, community questions future development',
    '{name} market makers pull liquidity, order book shows visible gaps',
    '{name} draws regulatory inquiry, related trading pairs see volume spike',
]
MACRO_BEAR_TEMPLATES = [
    'Fed officials sound hawkish, risk assets under pressure',
    'US CPI comes in above expectations, markets scale back rate cut bets',
    'Crypto-linked ETFs see single-day net outflows as investors rotate to cash',
]
MACRO_BULL_TEMPLATES = [
    'US inflation cools below consensus, risk assets rally on easing rate expectations',
    'Spot digital-asset funds record strong net inflows as institutional demand picks up',
    'Central bank guidance turns dovish, liquidity conditions improve across risk markets',
]
# 保持向后兼容的旧常量名
MACRO_TEMPLATES = MACRO_BEAR_TEMPLATES

# 易与普通英文词碰撞的短代码：仅在全大写或带 $ 前缀时才视作币种代码
AMBIGUOUS_TICKERS = frozenset((
    'NEAR', 'LINK', 'HYPE', 'SOL', 'ADA', 'SUI', 'TRX', 'TON', 'RUNE', 'ONE',
    'GAS', 'WIN', 'SUN', 'NOVA', 'ZENITH', 'RAY', 'CAKE', 'COMP', 'MASK',
))

# 常见币种的英文全名 / 中文名 / 强关联生态实体指纹（匿名化时一并替换成匿名代号或泛化词）
FULL_NAMES = {
    'BTC': ['Bitcoin', 'Bitcoins', 'Bitcoinist', 'Bitcoin Magazine', 'Bitcoin News',
            'MicroStrategy', 'Michael Saylor', 'Saylor', 'Satoshi-era', 'Satoshi',
            'IBIT', 'FBTC', 'WBTC', 'cbBTC', '比特币'],
    'ETH': ['Ethereum Foundation', 'Ethereum', 'Ether', 'Etherscan', 'Vitalik Buterin', 'Vitalik',
            'Fusaka', 'Pectra', 'Dencun', 'ETHA', 'stETH', 'rETH', 'ETH2', '以太坊'],
    'SOL': ['Solana Foundation', 'Solana', 'SolanaFloor', 'Pump.fun', '索拉纳'],
    'XRP': ['Ripple Labs', 'Ripple', 'XRPL', 'Brad Garlinghouse', 'Garlinghouse', '瑞波币'],
    'BNB': ['Binance Coin', 'BNB Chain', '币安币'],
    'DOGE': ['Dogecoin', '狗狗币'],
    'ADA': ['Cardano', 'CardanoFeed', 'Charles Hoskinson', 'Hoskinson', '卡尔达诺'],
    'LINK': ['Chainlink'],
    'AVAX': ['Avalanche'],
    'LTC': ['Litecoin', '莱特币'],
    'TRX': ['TRON', 'Justin Sun'],
    'NEAR': ['NEAR Protocol'],
    'HYPE': ['Hyperliquid'],
    'SUI': ['Mysten Labs'],
    'ZEC': ['Zcash', 'Zashi', 'Barry Silbert', '大零币'],
}

# 跨币种通用强指纹（可能泄露头部平台/公链/机构身份）
GENERIC_ENTITY_MAP = {
    'Binance': 'MajorExchange',
    'Coinbase': 'MajorExchange',
    'BlackRock': 'MajorAssetMgr',
    'Grayscale': 'MajorAssetMgr',
    'Fidelity': 'MajorAssetMgr',
    'Bitwise': 'MajorAssetMgr',
    'VanEck': 'MajorAssetMgr',
    'ARK Invest': 'MajorAssetMgr',
    'Cathie Wood': 'AssetMgrExec',
    'BSC': 'MajorChain',
}

# 严格匿名文本清洗正则（消除年份/季度/财年与绝对价格锚点泄露）
_RE_QUARTER_YEAR = re.compile(r'\bQ[1-4][\s\-/]*(?:19|20)\d{2}\b', re.I)
_RE_FY_YEAR = re.compile(r'(?<![A-Za-z0-9])FY[\s\-/\']*(?:(?:19|20)\d{2}|\d{2})(?![A-Za-z0-9])', re.I)
_RE_CN_YEAR = re.compile(r'(?:19|20)\d{2}\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?)?')
_RE_EN_YEAR = re.compile(r'(?<![A-Za-z0-9])(?:19|20)\d{2}(?![A-Za-z0-9])')
_RE_DOLLAR_PRICE = re.compile(r'\$\s*\d{1,3}(?:,\d{3})*(?:\.\d+)?\s*[kKmMbB]?(?![A-Za-z0-9])'
                              r'|\$\s*\d+(?:\.\d+)?\s*[kKmMbB]?(?![A-Za-z0-9])')
_RE_NAKED_PRICE_CTX = re.compile(
    r'(\b(?:hits?|reaches?|reached|breaks?|broke|tops?|topped|passes?|passed|surpasses?|surpassed|'
    r'crosses?|crossed|falls?\s+below|drops?\s+below|dips?\s+below|slips?\s+below|trades?\s+at|'
    r'trading\s+at|above|below|over|under|near|around|target(?:s|ing)?|price\s+(?:of|at|near|above|below))\s+)'
    r'(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{4,}(?:\.\d+)?|\d+(?:\.\d+)?\s*[kKmM])(?![A-Za-z0-9%])',
    re.I,
)
_RE_UNIT_PRICE = re.compile(
    r'(?<![A-Za-z0-9])(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{3,}(?:\.\d+)?|\d+(?:\.\d+)?\s*[kK])\s*'
    r'(?:USD|USDT|USDC|dollars?)(?![A-Za-z0-9])',
    re.I,
)
_RE_CN_PRICE_CTX = re.compile(
    r'((?:价格|报价|价位|目标价|现价|均价|支撑位?|阻力位?|突破|跌破|涨破|涨至|涨到|跌至|跌到|'
    r'回落至|回落到|回升至|回升到|反弹至|反弹到|上探至?|下探至?|站上|触及|位于|约为|高于|低于|逼近)\s*)'
    r'(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{4,}(?:\.\d+)?|\d+(?:\.\d+)?\s*[kKmM])'
    r'(?![A-Za-z0-9%年月日天倍个条笔名家])',
    re.I,
)


def strict_sanitize_text(text: str) -> str:
    """严格匿名清洗：移除年份（含中文 YYYY年、FY2025、Q3 2025）与绝对价格锚点（含中英文无 $ 价格）。"""
    if not text:
        return ''
    s = _RE_QUARTER_YEAR.sub('[PERIOD]', text)
    s = _RE_FY_YEAR.sub('[PERIOD]', s)
    s = _RE_CN_YEAR.sub('[DATE]', s)
    s = _RE_EN_YEAR.sub('[YEAR]', s)
    s = _RE_DOLLAR_PRICE.sub('[PRICE]', s)
    s = _RE_UNIT_PRICE.sub('[PRICE]', s)
    s = _RE_NAKED_PRICE_CTX.sub(r'\1[PRICE]', s)
    s = _RE_CN_PRICE_CTX.sub(r'\1[PRICE]', s)
    return s

# 禁止生成的英文高频 4 字母碰撞词
_RESERVED_CODES = frozenset((
    'FUND', 'CASH', 'NEWS', 'TERM', 'HYPE', 'LINK', 'NEAR', 'DATA', 'COIN',
    'BANK', 'HOLD', 'SELL', 'BULL', 'BEAR', 'HIGH', 'LOWS', 'RATE', 'RISK',
    'TEST', 'SWAP', 'DEFI', 'MEME', 'USDT', 'USDC', 'BUSD', 'DOGE', 'AVAX',
    'NOVA', 'PERP', 'SPOT',
))


def apply_price_paths(closes, paths):
    """就地修改 closes[sym][day]（字符串价格），返回生效的 day 范围便于记录。"""
    log = []
    for spec in paths or []:
        sym = spec['symbol']; d0 = int(spec['day']); levels = [float(x) for x in (spec.get('levels') or [])]
        c = closes.get(sym)
        if not c or not levels:
            continue
        first, last = None, None
        for day in sorted(c):
            if day < d0:
                continue
            lvl = levels[min(day - d0, len(levels) - 1)]
            c[day] = str(max(1e-8, float(c[day]) * lvl))
            if first is None:
                first = day
            last = day
        log.append(dict(symbol=sym, from_day=d0, levels=levels, first_day=first, last_day=last))
    return log


def scale_qvol_by_paths(qvol, paths):
    """同步按 price_paths 倍率缩放对应标的成交额，避免改价后量价脱节。"""
    for spec in paths or []:
        sym = spec['symbol']; d0 = int(spec['day']); levels = [float(x) for x in (spec.get('levels') or [])]
        qs = qvol.get(sym)
        if not qs or not levels:
            continue
        for day in list(qs):
            if day < d0:
                continue
            lvl = levels[min(day - d0, len(levels) - 1)]
            qs[day] = float(qs[day]) * max(0.05, lvl)


def synthetic_news(paths_log, *, seed=42, start_day=0):
    """为每条价格干预生成配套标题（逐日增量因果触发，绝不读取未来 levels）。

    - 仅根据价格路径变动**实际发生当日**相对前一日倍数的增量决定多空方向与是否触发；
    - 去除跨币种顺序敏感去重：同日同方向宏观新闻使用独立确定性种子生成并按内容排序。
    """
    rows = []
    macro_events: dict[tuple[int, str], dict] = {}
    for p in paths_log:
        lv = p.get('levels') or []
        if not lv:
            continue
        sym = str(p['symbol'])
        key = sym.replace('USDT', '')
        from_day = int(p['from_day'])
        for idx, cur_raw in enumerate(lv):
            day = from_day + idx
            prev_lvl = 1.0 if idx == 0 else float(lv[idx - 1])
            cur_lvl = float(cur_raw)
            if prev_lvl <= 0:
                continue
            rel = cur_lvl / prev_lvl - 1.0
            if abs(rel) < 0.05:
                continue
            direction = 'bull' if rel > 0 else 'bear'
            day_seed = sha1(f'{seed}:sym:{sym}:{day}:{direction}'.encode('utf-8')).hexdigest()
            sym_rnd = random.Random(int(day_seed[:16], 16))
            pool = PUMP_TEMPLATES if direction == 'bull' else DUMP_TEMPLATES
            title = sym_rnd.choice(pool).format(name=key)
            ts = day * 86400 * 1000
            rows.append(dict(
                date=_day_str(day),
                ts=ts,
                title=title,
                source='synthetic',
                query='synthetic',
                link='https://news.google.com/rss/articles/' + sha1(title.encode('utf-8')).hexdigest()[:16],
            ))
            # 单日显著大幅跳变时配一条方向一致的宏观新闻（与币种列表顺序完全无关）
            if abs(rel) >= 0.30:
                mkey = (day, direction)
                if mkey not in macro_events:
                    m_seed = sha1(f'{seed}:macro:{day}:{direction}'.encode('utf-8')).hexdigest()
                    m_rnd = random.Random(int(m_seed[:16], 16))
                    m_pool = MACRO_BULL_TEMPLATES if direction == 'bull' else MACRO_BEAR_TEMPLATES
                    m_title = m_rnd.choice(m_pool)
                    macro_events[mkey] = dict(
                        date=_day_str(day),
                        ts=ts,
                        title=m_title,
                        source='synthetic',
                        query='synthetic_macro',
                        link='https://news.google.com/rss/articles/' + sha1(m_title.encode('utf-8')).hexdigest()[:16],
                    )
    rows.extend(macro_events.values())
    rows.sort(key=lambda r: (r['date'], r['ts'], r['title']))
    return rows


def make_fake_coins(specs, closes, last_day, *, seed=1000):
    """伪造币种：从 spec.day-90 起生成随机游走价格 + levels 路径，返回 (closes新增, qvol, 路径log)。"""
    added, qvol, log = {}, {}, []
    for i, spec in enumerate(specs or []):
        sym = spec['symbol']; base = max(1e-4, float(spec.get('base_price', 1.0))); day = int(spec['day'])
        levels = [float(x) for x in (spec.get('levels') or [1.0])]
        noise = float(spec.get('vol', 0.04)); qv0 = float(spec.get('qv_usd', 2e6))
        rnd = random.Random(spec.get('seed', seed + i))
        start = day - 90
        cum = 0.0; series = {}
        for d in range(start, last_day + 1):
            cum += rnd.gauss(0, noise)
            lvl = levels[min(d - day, len(levels) - 1)] if d >= day else 1.0
            px = max(1e-6, round(base * math.exp(cum) * lvl, 6))
            series[d] = f'{px:.6f}'.rstrip('0').rstrip('.') if px < 1 else str(px)
        qvol[sym] = {d: qv0 * (0.8 + 0.4 * rnd.random()) for d in series}
        added[sym] = series
        log.append(dict(symbol=sym, from_day=day, levels=levels, fake=True, base_price=base))
    return added, qvol, log


def alias_map(universe, seed=7):
    """真实 symbol -> 匿名 symbol（保留 USDT 结尾；强制含字母+数字且永不撞原币名或英文词）。"""
    rnd = random.Random(seed)
    letters = 'ABCDEFGHJKLMNPQRSTUVWXYZ'
    digits = '23456789'
    alphabet = letters + digits
    forbidden = set(_RESERVED_CODES)
    for s in universe:
        base = s[:-4] if s.endswith('USDT') else s
        forbidden.add(base.upper())
        forbidden.add(s.upper())
    used = set(); out = {}
    for s in sorted(universe):
        while True:
            code = ''.join(rnd.choice(alphabet) for _ in range(4))
            # 至少包含 1 个数字和 2 个字母，杜绝与普通英文词或纯数字碰撞
            if sum(ch in digits for ch in code) < 1 or sum(ch in letters for ch in code) < 2:
                continue
            if code in forbidden:
                continue
            a = code + 'USDT'
            if a not in used and a not in forbidden:
                used.add(a); break
        out[s] = a
    return out


def _anon_ref(prefix, text):
    """把原始链接换成不含真实币名/域名的确定性匿名引用。"""
    return f'{prefix}://' + sha1((text or '').encode('utf-8')).hexdigest()[:16]


def _build_single_pass_rewriter(mapping: dict[str, str]):
    """构造单遍原子替换函数，彻底消除链式二次替换、交易对粘连漏网及英文常用词误伤。"""
    ci_map: dict[str, str] = {}   # 大小写不敏感匹配表（key 统一小写）
    cs_map: dict[str, str] = {}   # 仅全大写或带 $ 匹配的易碰撞短词表
    cjk_map: dict[str, str] = {}  # 中文全名直接字面匹配

    def add_ci(src: str, dst: str):
        k = src.lower()
        if k not in ci_map:
            ci_map[k] = dst

    for real, alias in mapping.items():
        base = real[:-4] if real.endswith('USDT') else real
        code = alias[:-4]
        # 1) 完整交易对与常见粘连后缀（不区分大小写，防止 BINANCE:BTCUSDT 泄密码本）
        for quote in ('USDT', 'USDC', 'USD', 'PERP', 'BUSD'):
            add_ci(f'{base}{quote}', f'{code}{quote}')
            add_ci(f'${base}{quote}', f'${code}{quote}')
        # 2) 全名与强生态指纹（含中英文）
        for full in FULL_NAMES.get(base.upper(), []):
            if re.search(r'[A-Za-z0-9]', full):
                add_ci(full, code)
                if full.endswith('.'):
                    continue
                if full.isalpha() and len(full) >= 4:
                    add_ci(f"{full}'s", f"{code}'s")
            else:
                cjk_map[full] = code
        # 3) 短代码本身：易碰撞英文词仅匹配全大写或带 $ 前缀
        if base.upper() in AMBIGUOUS_TICKERS:
            cs_map[base.upper()] = code
            cs_map['$' + base.upper()] = '$' + code
            cs_map['$' + base.lower()] = '$' + code
            cs_map['$' + base.capitalize()] = '$' + code
        else:
            add_ci(base, code)
            add_ci('$' + base, '$' + code)
            add_ci(base + 's', code + 's')

    for k, v in GENERIC_ENTITY_MAP.items():
        add_ci(k, v)

    # 编译英文单遍联合正则（词长降序保证长词如 "Binance Coin" 先于 "Binance" 匹配）
    parts = []
    if cs_map:
        cs_terms = sorted(cs_map, key=len, reverse=True)
        # 带 $ 的词不需要前置非字母数字边界（但需后置非字母数字边界）
        for term in cs_terms:
            if term.startswith('$'):
                parts.append(r'(?:' + re.escape(term) + r'(?![A-Za-z0-9]))')
            else:
                parts.append(r'(?:(?<![A-Za-z0-9])' + re.escape(term) + r'(?![A-Za-z0-9]))')
    if ci_map:
        ci_terms = sorted(ci_map, key=len, reverse=True)
        for term in ci_terms:
            if term.startswith('$'):
                parts.append(r'(?i:' + re.escape(term) + r'(?![A-Za-z0-9]))')
            else:
                parts.append(r'(?i:(?<![A-Za-z0-9])' + re.escape(term) + r'(?![A-Za-z0-9]))')

    en_re = re.compile('|'.join(parts)) if parts else None
    cjk_re = re.compile('|'.join(re.escape(k) for k in sorted(cjk_map, key=len, reverse=True))) if cjk_map else None

    def _en_repl(m: re.Match) -> str:
        tok = m.group(0)
        if tok in cs_map:
            return cs_map[tok]
        return ci_map.get(tok.lower(), tok)

    def rewrite(text: str) -> str:
        s = text or ''
        if en_re is not None:
            s = en_re.sub(_en_repl, s)
        if cjk_re is not None:
            s = cjk_re.sub(lambda m: cjk_map[m.group(0)], s)
        return s

    return rewrite


def anonymize(closes, news_rows, universe, reddit_rows=(), *, seed=7, strict_anon: bool = False):
    """返回 (new_closes, new_news, new_reddit, new_universe, mapping)。

    使用单遍原子脱敏：覆盖交易对粘连（BTCUSDT）、中英文全名、生态强指纹、链接与 Reddit 专属版块，
    并对易碰撞常用英文词（near/link/hype 等）仅在全大写或带 $ 时替换，彻底消除误伤与二次串改。
    开启 `strict_anon=True` 时额外执行 `strict_sanitize_text`，脱敏年份/财年/中文日期与绝对价格锚点。
    """
    m = alias_map(universe, seed=seed)
    rewrite = _build_single_pass_rewriter(m)

    def _clean(text: str) -> str:
        out = rewrite(text)
        return strict_sanitize_text(out) if strict_anon else out

    # 识别单币专属 Reddit 子版块名（如 Bitcoin / ethereum），统一泛化避免 2 币专属指纹暴露身份
    coin_sub_names = set()
    for real in m:
        base = real[:-4] if real.endswith('USDT') else real
        coin_sub_names.add(base.lower())
        for full in FULL_NAMES.get(base.upper(), []):
            coin_sub_names.add(full.lower())

    new_closes = {m[k]: v for k, v in closes.items() if k in m}
    new_rows = []
    for r in news_rows:
        r2 = dict(r)
        r2['title'] = _clean(r.get('title', ''))
        if r2.get('source') and r2.get('source') != 'synthetic':
            r2['source'] = _clean(str(r2['source']))
        for key in ('link', 'url'):
            if r2.get(key):
                r2[key] = _anon_ref('news', r2[key])
        new_rows.append(r2)
    new_reddit = []
    for r in reddit_rows:
        r2 = dict(r)
        r2['title'] = _clean(r.get('title', ''))
        if r2.get('sub'):
            sub_low = str(r2['sub']).strip().lower()
            r2['sub'] = 'market_forum' if sub_low in coin_sub_names else rewrite(str(r2['sub']))
        for key in ('link', 'url'):
            if r2.get(key):
                r2[key] = _anon_ref('reddit', r2[key])
        new_reddit.append(r2)
    return new_closes, new_rows, new_reddit, [m[x] for x in universe if x in m], m


def normalize_strict_series(closes, qvol=None, *, seed=7, start_day: int | None = None):
    """强隔离匿名归一化（严格无未来前视）：仅使用 <= start_day 预热历史成交额中位数计算缩放。

    当 start_day 未提供时，仅使用首个交易日（min(qs)）成交额作为基准，杜绝读取任何未来天数据。
    """
    rnd = random.Random(seed + 991)
    new_closes = {}
    new_qvol = {} if qvol is not None else None
    for sym in sorted(closes):
        series = closes[sym]
        if not series:
            new_closes[sym] = {}
            if new_qvol is not None and sym in qvol:
                new_qvol[sym] = {}
            continue
        first_day = min(series)
        p0 = float(series[first_day])
        target_p0 = rnd.uniform(12.0, 180.0)
        scale = (target_p0 / p0) if p0 > 0 else 1.0
        new_closes[sym] = {d: str(max(1e-6, round(float(px) * scale, 6))) for d, px in series.items()}
        if new_qvol is not None and sym in qvol:
            qs = qvol[sym]
            if start_day is not None:
                cutoff = int(start_day)
                vals = [float(v) for d, v in qs.items() if int(d) <= cutoff and float(v) > 0]
            else:
                q_first = min(qs) if qs else None
                vals = [float(qs[q_first])] if (q_first is not None and float(qs[q_first]) > 0) else []
            if not vals and qs:
                q_first = min(qs)
                if float(qs[q_first]) > 0:
                    vals = [float(qs[q_first])]
            med_q = sorted(vals)[len(vals) // 2] if vals else 1.0
            target_q = rnd.uniform(15e6, 120e6)
            q_scale = target_q / med_q if med_q > 0 else 1.0
            new_qvol[sym] = {d: round(float(v) * q_scale, 2) for d, v in qs.items()}
    return new_closes, new_qvol


def _day_str(day_int):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(day_int * 86400, timezone.utc).strftime('%Y-%m-%d')
