# Issue #6 · E、E1、R2 共用历史季度名单。运行后下载 rotation_risk_jq.zip。
# 由 python -m research.studies.rotation.dynamic_pool.build_quarterly_jq 生成。整份复制到聚宽研究 Notebook。
from jqdata import *
import re

import pandas as pd

def _info(text):
    """回测使用平台日志。研究环境的 log 可能是 NumPy 对数函数。"""
    try:
        info = getattr(log, "info", None)
    except NameError:
        info = None
    if callable(info):
        info(text)
    else:
        print(text)

# run_query 单次返回行数有上限,且每只基金可能有多条公告记录,一次全查可能
# 被静默截断;小批量配合服务端过滤更稳。50 是 reversal_v1 的保守值。
BATCH_SIZE = 50
# 多标的 get_price 同理:单次标的数过大容易超时,100 是本项目惯例。
PRICE_BATCH_SIZE = 100
LIQUIDITY_DAYS = 20           # 均额统计窗口(交易日)
LIQUIDITY_MIN = 30_000_000.0  # 20日均成交额门槛(元)
LISTED_MIN_DAYS = 365         # 上市满 N 自然日
CASH_FUND_PATTERN = '货币|快线|快钱'
# 只认这些后缀:后缀是交易所定位符,不是指数身份;不去后缀会把同一指数拆成多组。
SUFFIX_RE = re.compile(r'\.(?:XSHG|XSHE|SH|SZ|CSI)$')
NAME_CODE_RE = re.compile(r'[（(](\d{6}(?:\.(?:XSHG|XSHE|SH|SZ|CSI))?)[）)]')


def plain_code(code):
    """去交易所后缀并大写:000300.XSHG / 000300.SH / 000300 归一为 000300。"""
    return SUFFIX_RE.sub('', str(code).strip().upper())


def index_identity(row):
    """单只ETF的指数标识,返回 (index_key, mapping_source)。

    只归并已知后缀的六位代码;非六位官方代码(如HSI)不参与归并,单列一组,
    保留暴露但没有去重收益——单列是安全的,错并才是事故。名称提取到多个
    不同代码视为歧义,退回按标准化名称分组;两者皆无记 unmapped。
    """
    raw = row.get('traced_index_code')
    if pd.notna(raw) and str(raw).strip():
        token = plain_code(raw)
        if token.isdigit() and len(token) == 6:
            return token, 'official_code'
        return token, 'unmapped_code'
    name = row.get('traced_index_name')
    if not (pd.notna(name) and str(name).strip()):
        return None, 'unmapped'
    keys = {plain_code(token) for token in NAME_CODE_RE.findall(str(name).upper())}
    if len(keys) == 1:
        return keys.pop(), 'parsed_code'
    display = 'NAME:' + re.sub(r'\s+', '', str(name)).upper()
    return display, 'name_ambiguous' if keys else 'name_only'


def classify_etfs(asof, batch_size=BATCH_SIZE, *, securities=None):
    """点时全量分类快照:全市场ETF带 index_key / pool_key / mapping_source /
    cash_like。未映射的 index_key、pool_key 为 NaN;这里不做政策剔除,
    也不做流动性与上市期过滤,供策略参数与人工盘点使用。
    securities 可传入同一 asof 的完整基金名单，方便与 LOF 共用一次查询。
    """
    date = pd.Timestamp(asof).normalize()
    date_str = str(date.date())
    if securities is None:
        securities = get_all_securities(['fund'], date=date_str)
    if securities is None or securities.empty:
        raise ValueError('历史基金名单为空')
    etfs = securities[securities['type'].astype(str).str.lower() == 'etf'].copy()
    codes = sorted(etfs.index)
    if not codes:
        raise ValueError('历史ETF名单为空')

    records = []
    for offset in range(0, len(codes), batch_size):
        batch = codes[offset:offset + batch_size]
        result = finance.run_query(query(finance.FUND_INVEST_TARGET).filter(
            finance.FUND_INVEST_TARGET.code.in_(batch),
            finance.FUND_INVEST_TARGET.pub_date <= date_str))
        if result is not None and not result.empty:
            records.append(result)

    if records:
        mapping = pd.concat(records, ignore_index=True)
        for field in ['pub_date', 'start_date', 'end_date']:
            mapping[field] = pd.to_datetime(mapping[field])
        # 公告日服务端已过滤,此处兜底防截断或脏行。
        mapping = mapping[mapping.pub_date <= date]
        # 只用 asof 当日已生效的记录,再按公告日取每只最新一条;同一公告日
        # 多条时取结果顺序最后一条,不保证稳定。
        mapping = mapping[(mapping.start_date <= date)
                          & (mapping.end_date.isna() | (mapping.end_date > date))]
        mapping = mapping.sort_values('pub_date').drop_duplicates('code', keep='last')
        etfs = etfs.join(mapping.set_index('code')[
            ['traced_index_name', 'traced_index_code']])
    else:
        etfs['traced_index_name'] = None
        etfs['traced_index_code'] = None

    identities = [index_identity(row) for _, row in etfs.iterrows()]
    etfs['index_key'] = [key for key, _ in identities]
    etfs['mapping_source'] = [source for _, source in identities]
    etfs['pool_key'] = etfs['index_key']
    # 货币类产品无论是否映射都不是想要的暴露;名称匹配只做剔除标记。
    etfs['cash_like'] = etfs['display_name'].astype(str).str.contains(
        CASH_FUND_PATTERN, na=False)
    _info('分类 %s:ETF=%d 有标识=%d 未映射=%d 现金类=%d'
          % (date_str, len(etfs), int(etfs.index_key.notna().sum()),
             int(etfs.index_key.isna().sum()), int(etfs.cash_like.sum())))
    return etfs



from pathlib import Path
import numpy as np
START, END = '2016-01-04', '2026-09-30'
POOL = []
import math
from builtins import all, any, min, max, sum, sorted, abs, round
from typing import Sequence
LOOKBACK_DAYS = 20

def trend_slope(closes: Sequence[float], last_price: float) -> float:
    """20 根已完成日线加当日价格，返回等权对数价格回归斜率。"""
    prices = [*closes[-LOOKBACK_DAYS:], last_price]
    if len(prices) != LOOKBACK_DAYS + 1 or not all(
            math.isfinite(price) and price > 0 for price in prices):
        return math.nan

    center = LOOKBACK_DAYS / 2
    origin = math.log(prices[0])
    numerator = math.fsum((i - center) * (math.log(price) - origin)
                          for i, price in enumerate(prices))
    return numerator / sum((i - center) ** 2 for i in range(len(prices)))

# 标准化后的指数简称、经济组。未知产品不猜测，保留在盘点表。
GROUPS = {
    "国内大盘": "沪深300 上证50 上证180 中证A50 中证A100 中证A500 中证100 MSCIA50",
    "国内中小盘": "中证500 中证1000 中证2000 国证2000",
    "国内市场": "中证全指 上证指数 上证综指 深证成指 深证100 北证50",
    "国内成长": "创业板 创业板50 创业板综 科创50 科创100 科创200 科创创业50 双创50",
    "国内风格": "红利 中证红利 上证红利 深证红利 红利低波 红利低波100 价值 成长 低波 沪深300价值 中证800价值",
    "美国": "标普500 纳指100 道琼斯 美国50 纳斯达克",
    "香港": "恒生 恒生国企 港股通50 港股通100 恒生中国企业",
    "日本": "日经225 日本东证",
    "德国": "德国", "法国": "法国", "印度": "印度", "巴西": "巴西",
    "沙特": "沙特", "东南亚": "东南亚",
    "贵金属": "黄金 上海金 白银", "工业商品": "有色期货 铜期货",
    "能源": "原油 能源化工 天然气期货", "农产品": "豆粕",
    "利率": "国债 5年国债 10年国债 30年国债 政金债 国债政金债 5年地方债 10年地方债",
    "信用": "城投债 信用债 公司债 短融", "转债": "可转债",
}
EXPOSURE = {name: group for group, names in GROUPS.items() for name in names.split()}
ALIASES = {"纳指": "纳指100", "纳斯达克100": "纳指100", "日经": "日经225",
           "恒生指数": "恒生", "日本东证指数": "日本东证", "十年国债": "10年国债",
           "金": "黄金", "创业板指": "创业板", "德国DAX": "德国", "法国CAC40": "法国"}
# 无指数映射时的产品识别。股票油气、黄金股、有色矿业均不作商品。
SPECIAL = {"501018": "原油", "161226": "白银", "164824": "印度",
           "510300": "沪深300", "159915": "创业板", "512100": "中证1000",
           "588000": "科创50", "513500": "标普500", "513100": "纳指100",
           "159920": "恒生", "513520": "日经225", "159561": "德国",
           "518880": "黄金", "511220": "城投债", "511380": "可转债",
           "159980": "有色期货", "159981": "能源化工", "159985": "豆粕",
           "511010": "5年国债", "515180": "中证红利"}
CAPITAL = 100000.
LABELS = ("A", "A_prime", "B", "C", "D", "E")
MIN_AMOUNT = 30_000_000


def category(code, name):
    if code in SPECIAL:
        return SPECIAL[code]
    token = re.sub(r"\s+", "", name.upper()).split("ETF")[0]
    token = ALIASES.get(token, token)
    return token if token in EXPOSURE else None


def select(records, corr):
    """排序后做两次去重。低于 100 个重叠收益时无证据合并。"""
    chosen, kept = {}, []
    for row in sorted(records, key=lambda r: (-r["money"] if r["B"] else 0, r["code"])):
        code = row["code"]
        if not row["B"]:
            continue
        key = row["index_key"]
        if key in chosen:
            row["reason"] = "同指数 " + chosen[key]
            continue
        chosen[key] = code
        row["C"] = True
        for prior in kept:
            if row["group"] and prior["group"] == row["group"] and corr.at[code, prior["code"]] > .8:
                row["reason"] = "同组高相关 " + prior["code"]
                break
        else:
            row["D"] = True
            kept.append(row)


def build_pools(calendar, days, frames, inventory_at, history_only=False):
    close = pd.DataFrame({c: f.hfq_close for c, f in frames.items()}).reindex(calendar)
    amount = pd.DataFrame({c: f.amount for c, f in frames.items()}).reindex(calendar)
    returns = np.log(close).diff()
    pools, audit = {}, []
    previous = None
    for day in days:
        period = day.to_period("Q")
        if period != previous:
            i = calendar.get_loc(day)
            if i < 121:
                raise ValueError("季度前缺少必要历史")
            asof = calendar[i-1]
            inventory = inventory_at(asof)
            if not inventory:
                if previous is None:
                    raise ValueError("首期缺少基金名单")
                audit.extend(dict(row, asof=asof, money=np.nan, reason="名单缺失沿用上期")
                             for row in rows)
                previous = period
                pools[day] = current
                continue
            history = close.iloc[:i].count()
            money = amount.iloc[i-20:i].mean(skipna=False)
            rows = []
            prior = set(current["B"] + current["E"]) if previous is not None else set()
            for code in sorted(set(inventory) | set(POOL) | prior):
                name, token, key = inventory.get(code, (code, None, None))
                avg = money.get(code, np.nan)
                mature = code in inventory and history.get(code, 0) >= 120
                active = mature and (history_only or avg >= MIN_AMOUNT)
                if not np.isfinite(avg):
                    avg = 0.
                reason = ("未分类或范围外" if not token else "历史不足" if history.get(code, 0) < 120
                          else "成交额不足或缺失" if not active else "入选")
                rows.append(dict(asof=asof, code=code, name=name, index_key=key,
                                 group=EXPOSURE.get(token), money=avg, A=code in POOL,
                                 A_prime=code in POOL and active, B=active and bool(token),
                                 C=False, D=False, E=False, mature=mature and bool(token), reason=reason))
            candidates = [r["code"] for r in rows if r["B"]]
            if not candidates:
                if previous is None:
                    raise ValueError("首期候选为空，请检查行情和分类")
                for row in rows:
                    for label in LABELS:
                        row[label] = row["code"] in current[label]
                    row["reason"] = "空池沿用上期"
            else:
                broad = [dict(r, B=True) for r in rows if r["mature"]]
                corr = returns.iloc[i-120:i][[r["code"] for r in broad]].corr(min_periods=100)
                select(rows, corr)
                select(broad, corr)
                # 均额从高到低选代表，取消门槛只能增加低成交额候选。
                extra = {r["code"] for r in broad if r["D"]}
                for row in rows:
                    row["E"] = row["code"] in extra
                    assert not row["D"] or row["E"]
                current = {label: [r["code"] for r in rows if r[label]] for label in LABELS}
            audit.extend(rows)
            previous = period
        pools[day] = current
    return pools, pd.DataFrame(audit)


def eligible_for_entry(universe, units, money):
    """成交额约束买入，不因均额下降清退已有持仓。"""
    return [c for c in universe if c in units or money[c] >= MIN_AMOUNT]


def execute(cash, units, ranked, px, raw, buy_money=None, min_amount=MIN_AMOUNT, weights=None):
    """以复权份额持仓，按原始价格取整手，缺价跳过整批。"""
    held, want = set(units), set(ranked)
    if held == want:
        return cash, "hold"
    if any(not (px[c] > 0 and raw[c] > 0) for c in held | want):
        return cash, "skip"

    def quantity(c, budget):
        amount = max(0, min(budget - 5, budget / 1.0002))
        return int(amount / raw[c] / 100) * 100 * raw[c] / px[c]

    def trade(c, delta):
        nonlocal cash
        value = delta * px[c]
        if abs(value) < .01:
            return
        cash -= value + max(5, abs(value) * .0002)
        units[c] = units.get(c, 0) + delta
        if units[c] * px[c] < .001:
            del units[c]

    for c in sorted(held - want):
        trade(c, -units[c])
    capital = cash + sum(q * px[c] for c, q in units.items())
    goal = {c: quantity(c, capital / len(ranked) if weights is None else capital * weights[c])
            for c in ranked}
    for side in (-1, 1):
        for c in ranked:
            if side > 0 and buy_money is not None and not buy_money[c] >= min_amount:
                continue
            lot = 100 * raw[c] / px[c]
            gap = side * (goal[c] - units.get(c, 0))
            qty = max(0, np.floor(gap / lot + 1e-7)) * lot
            trade(c, -qty if side < 0 else min(qty, quantity(c, cash)))
    assert cash >= -.01
    return cash, "trade"



def checked_volume(raw, symbol):
    """用当日成交额和未复权价格识别份或手，只检查数量级，不估算成交价。"""
    if raw[["volume", "high", "low"]].isna().any().any():
        raise ValueError("缺少成交检查字段 " + symbol)
    raw = raw.loc[raw.volume > 0].copy()
    ratio = raw.amount / (raw.volume * raw.open)
    lots = ratio.between(50, 200)
    invalid = ~(lots | ratio.between(.5, 2.))
    if raw.empty or invalid.any():
        raise ValueError("成交量单位异常 " + symbol + " " + str(ratio[invalid].head()))
    if lots.any():
        raw.loc[lots, "volume"] *= 100
        print(symbol, int(lots.sum()), "日成交量由手转换为份")
    return raw

def jq_data(execution=False, include_all=False, frame_cache=None):
    calendar = pd.DatetimeIndex(get_trade_days(start_date="2015-01-01", end_date=END))
    dates = calendar[calendar >= START]
    snapshots, codes = {}, {}
    for first in dates[~dates.to_period("Q").duplicated()]:
        date = calendar[calendar.get_loc(first)-1]
        try:
            funds = get_all_securities(["fund"], date=str(date.date()))
            etfs = classify_etfs(date, securities=funds)
        except (NameError, AttributeError, TypeError):
            raise
        except Exception as error:
            if execution or not snapshots:
                raise
            print("建池失败，沿用上一季", date, error)
            snapshots[date] = None
            continue
        inventory = {}
        for symbol, row in funds.iterrows():
            code = symbol.split(".")[0]
            if symbol not in etfs.index and code not in ("501018", "161226", "164824"):
                continue
            if include_all and symbol in etfs.index and etfs.at[symbol, "cash_like"]:
                continue
            name = str(row.display_name)
            token = category(code, name)
            key = etfs.at[symbol, "index_key"] if symbol in etfs.index else None
            if pd.isna(key):
                key = token
            inventory[code] = (name, token, key)
            if token or code in POOL or (include_all and key):
                codes[code] = symbol
        snapshots[date] = inventory
        print(date.date(), len(inventory), len(codes))
    if set(POOL) - set(codes):
        raise ValueError("缺少基准基金 " + str(set(POOL) - set(codes)))
    frames = {} if frame_cache is None else frame_cache
    for n, (code, symbol) in enumerate(sorted(codes.items()), 1):
        if code in frames:
            continue
        if include_all and n % 100 == 0:
            print("日线进度", n, "/", len(codes))
        def prices(fields, fq):
            data = get_price(symbol, start_date="2015-01-01", end_date=END,
                             frequency="daily", fields=fields, skip_paused=True, fq=fq)
            if data is None or data.empty:
                raise ValueError("缺少行情 " + symbol)
            return data
        fields = ["open", "money"]
        if execution:
            fields += ["high", "low", "volume"]
        raw = prices(fields, None).rename(columns={"money": "amount"})
        adjusted = prices(["open", "close"], "pre").add_prefix("hfq_")
        if execution:
            if not raw.index.equals(adjusted.index) or not raw.index.is_unique:
                raise ValueError("原价与复权行情日期不一致或重复 " + symbol)
            raw = checked_volume(raw, symbol)
        frames[code] = raw.join(adjusted, how="inner").dropna()
    return calendar, frames, snapshots.__getitem__

from functools import lru_cache
from types import SimpleNamespace
from zipfile import ZipFile, ZIP_DEFLATED
q = SimpleNamespace(CAPITAL=CAPITAL, MIN_AMOUNT=MIN_AMOUNT, trend_slope=trend_slope, execute=execute)
PARTICIPATION = 0.005
LOOKBACK = 20
DAILY_LIMIT = 0.01

def plan(ranked, held, money, nav, participation=None, classes=None):
    """按收盘净值估算整仓容量。仅余一仓时重算门槛，允许同类下一名递补。"""
    def pick(minimum):
        selected = []
        for code in ranked:
            if code not in held and not money[code] >= minimum:
                continue
            if classes and selected and classes[code] == classes[selected[0]]:
                continue
            selected.append(code)
            if len(selected) == 2:
                break
        return selected

    minimum = q.MIN_AMOUNT if participation is None else nav / 2 / participation
    target = pick(minimum)
    if participation is not None and len(target) == 1:
        minimum = nav / participation
        target = pick(minimum)
    return target, minimum

def prepare_market(calendar, days, frames, quarters, rankings=None, stream=False, quote_factory=None):
    """日期用 ISO 字符串。行情已对齐完整交易日历，含首季前的预热期。"""
    for f in frames.values():
        f["vwap"] = (f.amount / f.volume).clip(f.low, f.high)
        f["factor"] = f.hfq_open / f.open
        f["mark"] = f.hfq_close.ffill()
        rolling = f.amount.rolling(20, min_periods=20)
        f["money"] = rolling.mean()
        f["guarded"] = np.minimum(f.money, rolling.median())
        move = f.mark.pct_change(fill_method=None)
        f["locked"] = move.where((f.high == f.low) & (move.abs() > .09), 0.)

    def panel(key):
        return pd.DataFrame({code: f[key] for code, f in frames.items()})

    prices = panel("mark")
    cols = {code: j for j, code in enumerate(prices.columns)}
    values = prices.values
    fields = ("open", "vwap", "factor", "mark", "money", "guarded", "locked", "volume")
    data = [panel(k).reindex(columns=prices.columns).values for k in fields]
    codes = list(prices.columns)

    def sessions():
        previous = None
        for i, day in days.items():
            period = pd.Period(day, freq="Q")
            if period != previous:
                classes = quarters[calendar[i-1]]
                previous = period
            scores = {c: q.trend_slope(values[i-20:i, cols[c]], values[i, cols[c]]) for c in classes}
            ranked = sorted((c for c in classes if scores[c] > 0), key=lambda c: (-scores[c], c))
            quotes = [quote_factory(cols, matrix[i]) if quote_factory else dict(zip(codes, matrix[i]))
                      for matrix in data]
            if rankings is not None:
                rankings.extend((day, j, c, scores[c], quotes[4][c]) for j, c in enumerate(ranked, 1))
            yield (day, (ranked, classes), *quotes)

    # 扩池时逐日消费，避免为全部交易日同时保留数百万条行情字典项。
    return (sessions() if stream else list(sessions())), prices

def replay(market, participation=None, grouped=False, volume_limit=1., vwap=False, median_guard=False,
           *, allocation=None, reference=None, freeze=False, buy_filter=None, initial_cash=None,
           entry_nav=None, adjust_rank=None):
    cash, units, target = q.CAPITAL if initial_cash is None else initial_cash, {}, []
    weights = None
    previous_money = previous_gate = None
    minimum = q.MIN_AMOUNT
    daily, trades = [], []
    for date, (ranked, classes), opening, average, factor, marks, money, guarded, locked, volume in market:
        raw = average if vwap else opening
        fills = {c: raw[c] * factor[c] for c in units.keys() | set(target)}
        old_cash, before = cash, units.copy()
        cash, event = q.execute(cash, units, target, fills, raw, previous_gate, minimum, weights)
        # 全天信息只用于事后撮合。用实际份额核对容量，受阻时整批回滚。
        batch = []
        blocked = []
        for c in sorted(before.keys() | units.keys()):
            delta = units.get(c, 0) - before.get(c, 0)
            if not delta:
                continue
            value = delta * fills[c]
            share = abs(delta) * factor[c] / volume[c]
            if share > volume_limit + 1e-10 or delta * locked[c] > 0:
                blocked.append(c)
            batch.append(dict(date=date, code=c, value=value, minimum=minimum,
                              avg_amount=previous_money[c], volume_share=share,
                              fraction=abs(value)/previous_money[c] if previous_money[c] > 0 else np.nan))
        if blocked:
            cash, units, event = old_cash, before, "blocked"
        else:
            trades.extend(batch)
        nav = cash + sum(qty * marks[c] for c, qty in units.items())
        gate = guarded if median_guard else money
        if buy_filter is not None:
            # 排名保留已有持仓，资格同时约束次日新买入和加仓，成交审计沿用真实均额。
            gate = buy_filter(date, ranked, gate)
        # 归因对照可以指定准入用的收盘净值，实际记账、持仓和成交仍然独立。
        budget = nav if entry_nav is None else entry_nav[date]
        if adjust_rank is not None:
            ranked = adjust_rank(date, ranked, set(units), gate, budget)
        planned, threshold = plan(ranked, units, gate, budget, participation, classes if grouped else None)
        daily.append(dict(date=date, nav=nav, held=" ".join(sorted(units)), target=" ".join(target),
                          event=event, next_target=" ".join(planned), next_minimum=threshold,
                          cash=cash, single=len(units) == 1, blocked_by=" ".join(blocked)))
        if allocation is not None:
            # 同一持仓下，仅替换准入所用净值，记录资金规模带来的选取差异。
            record = daily[-1]
            if reference is not None:
                ref = reference.loc[date]
                other, _ = plan(ranked, units, gate, ref.nav, participation)
                record["nav_changes_signal"] = other != planned
                if freeze:
                    # 归因对照沿用基准信号和门槛，不作为可交易策略。
                    planned, threshold = ref.next_target.split(), ref.next_minimum
                    record.update(next_target=ref.next_target, next_minimum=threshold)
            held = {c: qty * marks[c] / nav for c, qty in units.items()}
            weights, details = allocation(date, planned, held, gate, nav)
            record.update(details)
            record["held_weights"] = " ".join(f"{c}={held[c]:.6f}" for c in sorted(held))
            record["next_weights"] = " ".join(f"{c}={weights[c]:.6f}" for c in planned)
        previous_money, previous_gate, minimum, target = money, gate, threshold, planned
    columns = ["date", "code", "value", "minimum", "avg_amount", "volume_share", "fraction"]
    return pd.DataFrame(daily).set_index("date"), pd.DataFrame(trades, columns=columns)

def performance(path, trades, base, end, capital=CAPITAL):
    part = path.loc[:end]
    nav = part.nav
    years = (pd.Timestamp(nav.index[-1]) - pd.Timestamp(nav.index[0])).days / 365.25
    drawdown = nav / nav.cummax() - 1
    bottom = drawdown.idxmin()
    traded = trades[trades.date <= end]
    turnover = traded.value.abs().groupby(traded.date).sum().reindex(nav.index, fill_value=0.)
    fees = (traded.value.abs() * .0002).clip(lower=5.).sum()
    row = dict(cagr=(nav.iloc[-1] / capital)**(1 / years) - 1,
               drawdown=drawdown.min(), peak=nav.loc[:bottom].idxmax(), trough=bottom,
               volatility=nav.pct_change().std() * np.sqrt(250), final=nav.iloc[-1],
               avg_cash=(part.cash / nav).mean(), annual_turnover=(turnover / nav.shift()).sum() / years,
               fees=fees, trade_days=part.event.eq("trade").sum(),
               blocked=part.event.eq("blocked").sum(), skipped=part.event.eq("skip").sum(),
               over_one_pct=(traded.volume_share > .01 + 1e-10).sum(),
               changed_targets=(part.next_target != base.next_target.loc[:end]).sum(),
               changed_holdings=(part.held != base.held.loc[:end]).sum(),
               nav_changes_signal=part.nav_changes_signal.sum() if "nav_changes_signal" in part else 0)
    annual = nav.groupby(nav.index.str[:4]).last()
    row.update((annual / annual.shift().fillna(capital) - 1).to_dict())
    return row

def drawdown_windows(paths):
    """按 E1 账户各次独立回撤的同一峰谷日期比较。"""
    base = paths["E1"].nav
    dd = base / base.cummax() - 1
    for _, series in dd.groupby(dd.eq(0).cumsum()):
        if series.min() >= 0:
            continue
        start, end = series.index[0], series.idxmin()
        for label, path in paths.items():
            period = path.loc[start:end]
            yield dict(peak=start, trough=end, variant=label, base_drawdown=series.min(),
                       period_return=period.nav.iloc[-1] / period.nav.iloc[0] - 1,
                       start_held=period.held.iloc[0], start_cash=period.cash.iloc[0]/period.nav.iloc[0],
                       avg_cash=(period.cash / period.nav).mean())

def equal_weights(date, planned, held, money, nav):
    return {c: 1. / len(planned) for c in planned}, {}

def save_tables(tables, output):
    folder = Path(output)
    folder.mkdir(parents=True, exist_ok=True)
    with ZipFile(str(folder) + ".zip", "w", ZIP_DEFLATED) as archive:
        for name, table in tables.items():
            file = folder / (name + ".csv")
            table.to_csv(str(file), index=False)
            archive.write(str(file), file.name)

def risk_weights(returns, inverse, limit):
    """按收盘到收盘的日收益估算风险。双仓有零波动时回退等权。"""
    n = returns.shape[1]
    weights = np.full(n, 1. / n)
    if not np.isfinite(returns).all():
        raise ValueError("风险窗口缺少估值")
    vol = returns.std(axis=0, ddof=1)
    fallback = bool(inverse and n > 1 and (vol <= 1e-12).any())
    if inverse and n > 1 and not fallback:
        weights = (1 / vol) / np.sum(1 / vol)
    # 同期日收益组合的样本标准差包含协方差项。
    sigma = (returns @ weights).std(ddof=1)
    if limit is not None and sigma > limit:
        weights *= limit / sigma
    return weights, sigma, fallback

def allocator(prices, inverse=False, limit=None, exposure=1., lookback=LOOKBACK):
    returns = prices.pct_change(fill_method=None).values
    locations = {day: i for i, day in enumerate(prices.index)}
    columns = {code: j for j, code in enumerate(prices.columns)}

    @lru_cache(maxsize=8192)
    def estimate(date, codes):
        end = locations[date] + 1
        if end <= lookback:
            raise ValueError(f"需要至少 {lookback + 1} 个收盘价")
        window = returns[end-lookback:end, [columns[c] for c in codes]]
        return risk_weights(window, inverse, limit)

    def allocate(date, planned, held, money, nav):
        if not planned:
            return {}, dict(sigma=np.nan, risk_scale=1., fallback=False, capacity_cut=0.)
        weights_at_risk, sigma, fallback = estimate(date, tuple(planned))
        raw = exposure * weights_at_risk
        weights = {}
        for code, weight in zip(planned, raw):
            # 沿用等权准入，额外限制超配部分。容量下降本身不强制减持。
            available = money[code] * PARTICIPATION / nav if money[code] > 0 else 0.
            weights[code] = min(weight, max(held.get(code, 0.), available))
        return weights, dict(sigma=sigma, risk_scale=raw.sum(), fallback=fallback,
                             capacity_cut=raw.sum() - sum(weights.values()))
    return allocate

def run_risk(source, output):
    calendar, frames, inventory_at = source
    days = calendar[(calendar >= START) & (calendar <= END)]
    if days.empty or str(days[0].date()) != START or str(days[-1].date()) != END:
        raise ValueError("行情区间不完整")
    _, audit = build_pools(calendar, days, frames, inventory_at)
    if audit.reason.isin(["空池沿用上期", "名单缺失沿用上期"]).any():
        raise ValueError("季度名单不完整，请核查历史数据")
    selected = audit[audit.E]
    quarters = {str(date.date()): rows.code.tolist() for date, rows in selected.groupby("asof")}
    bars = {}
    dates = pd.Series(calendar.strftime("%Y-%m-%d"))
    for code in sorted(selected.code.unique()):
        frame = frames[code].reindex(calendar)
        frame.index = dates.values
        bars[code] = frame
    rankings = []
    market, prices = prepare_market(dates, dates[(dates >= START) & (dates <= END)],
                                    bars, quarters, rankings)
    paths, fills, records = {}, {}, []
    for label, rate, policy in [
            ("E", None, equal_weights),
            ("E1", PARTICIPATION, equal_weights),
            ("R2", PARTICIPATION, allocator(prices, inverse=True, limit=DAILY_LIMIT))]:
        path, trades = replay(market, participation=rate, allocation=policy, reference=paths.get("E1"))
        paths[label] = path
        fills[label] = trades
    for label in ("E", "E1", "R2"):
        for end in ("2025-12-31", END):
            records.append(dict(variant=label, end=end,
                                **performance(paths[label], fills[label], paths["E1"], end)))

    summary = pd.DataFrame(records)
    tables = {
        "summary": summary,
        "pools": audit[["asof", "code", "name", "index_key", "group", "money", "mature", "E"]],
        "rankings": pd.DataFrame(rankings, columns=["date", "rank", "code", "score", "avg_amount"]),
        "accounts": pd.concat([p.reset_index().assign(variant=k) for k, p in paths.items()],
                              ignore_index=True, sort=False),
        "trades": pd.concat([t.assign(variant=k) for k, t in fills.items()], ignore_index=True),
        "drawdowns": pd.DataFrame(list(drawdown_windows(paths))),
    }
    save_tables(tables, output)
    cols = ["variant", "end", "cagr", "drawdown", "volatility", "avg_cash", "trade_days",
            "blocked", "skipped", "over_one_pct", "changed_holdings"]
    print(len(quarters), "个季末", len(days), "个交易日", output + ".zip")
    print(summary[cols].round(4).to_string(index=False))

risk_source = jq_data(execution=True)
run_risk(risk_source, 'rotation_risk_jq')