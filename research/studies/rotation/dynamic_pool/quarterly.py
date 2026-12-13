"""季度资产池对照。日线收盘决策，次日开盘模拟成交。"""
import re
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

from research.studies.rotation.build_replay import START, END, POOL, ROOT, trend_slope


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


def local_data():
    path = ROOT / "research/data/etf_daily_ad/etf_daily"
    with sqlite3.connect((ROOT / "data/fund_names.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
        names = dict(db.execute("select code,name from securities"))
    inventory, frames = {}, {}
    for file in sorted(path.glob("*.csv")):
        code = file.stem
        name = names.get(code, code)
        token = category(code, name)
        inventory[code] = (name, token, token)
        if token or code in POOL:
            data = pd.read_csv(file, index_col="date", parse_dates=True).sort_index()
            frames[code] = data.loc[data.quality == "ok", ["open", "hfq_open", "hfq_close", "amount"]]
    calendar = pd.read_csv(path.parent / "wide_close.csv", usecols=["date"], parse_dates=["date"])
    return pd.DatetimeIndex(calendar.date), frames, lambda date: inventory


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


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--history-only", action="store_true", help="取消成交额准入，仍按成交额选代表")
    flag = parser.parse_args().history_only
    output = Path(__file__).parents[1] / "results" / ("quarterly_history" if flag else "quarterly_de")
    run(local_data, output, flag)
