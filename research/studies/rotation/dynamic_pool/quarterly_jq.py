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
POOL = ['510300', '159915', '515180', '512100', '588000', '513500', '513100', '159920', '513520', '159561', '518880', '159980', '159985', '511220', '511380', '501018']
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

def run(source, output, history_only=False):
    calendar, frames, inventory_at = source()
    days = calendar[(calendar >= START) & (calendar <= END)]
    if str(days[0].date()) != START or str(days[-1].date()) != END:
        raise ValueError("行情区间不完整")
    pools, audit = build_pools(calendar, days, frames, inventory_at, history_only)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    audit.to_csv(output / "pools.csv", index=False)
    cols = sorted({c for p in pools.values() for group in p.values() for c in group})
    def panel(field):
        return pd.DataFrame({c: frames[c][field] for c in cols}).reindex(calendar)

    closes = panel("hfq_close").ffill()
    money = panel("amount").rolling(20, min_periods=20).mean().loc[days].to_dict("records")
    opening = panel("hfq_open").loc[days].to_dict("records")
    raw = panel("open").loc[days].to_dict("records")
    marks = closes.loc[days].to_dict("records")
    values = closes.values  # 兼容聚宽研究环境的旧版 pandas
    accounts = {k: [CAPITAL, {}, []] for k in LABELS}
    rankings, records = [], []
    for t, day in enumerate(days):
        i = calendar.get_loc(day)
        scores = {c: trend_slope(values[i-20:i, j], values[i, j]) for j, c in enumerate(cols)}
        for label, (cash, units, target) in accounts.items():
            daily_gate = label == "E" and not history_only
            buy_money = money[t-1] if daily_gate and t else None
            cash, event = execute(cash, units, target, opening[t], raw[t], buy_money)
            nav = cash + sum(q * marks[t][c] for c, q in units.items())
            universe = pools[day][label]
            if daily_gate:
                universe = eligible_for_entry(universe, units, money[t])
            ranked = sorted((c for c in universe if scores[c] > 0), key=lambda c: (-scores[c], c))
            rankings.extend((day, label, j, c, scores[c]) for j, c in enumerate(ranked, 1))
            accounts[label] = [cash, units, ranked[:2]]
            records.append(dict(date=day, variant=label, nav=nav, size=len(universe),
                                held=" ".join(sorted(units)), target=" ".join(target), event=event,
                                added=" ".join(sorted(units.keys() - accounts["A"][1].keys())),
                                displaced=" ".join(sorted(accounts["A"][1].keys() - units.keys()))))
    daily = pd.DataFrame(records)
    daily.to_csv(output / "accounts.csv", index=False)
    pd.DataFrame(rankings, columns=["date","variant","rank","code","score"]).to_csv(
        output / "rankings.csv", index=False)
    results = []
    for label, part in daily.groupby("variant"):
        nav = part.set_index("date").nav
        years = (days[-1] - days[0]).days / 365.25
        row = dict(variant=label, mean_pool=part["size"].mean(), final=nav.iloc[-1],
                   cagr=(nav.iloc[-1]/CAPITAL)**(1/years)-1, drawdown=(nav/nav.cummax()-1).min(),
                   trades=(part.event == "trade").sum(), skipped=(part.event == "skip").sum(),
                   changed=((part.added != "") | (part.displaced != "")).sum())
        annual = nav.groupby(nav.index.year).last()
        yearly = annual/annual.shift(1).fillna(CAPITAL)-1
        row.update({str(year): value for year, value in yearly.items()})
        results.append(row)
    summary = pd.DataFrame(results)
    summary.to_csv(output / "summary.csv", index=False)
    print(summary.round(4).to_string(index=False))

run(jq_data, 'rotation_quarterly_de_jq')