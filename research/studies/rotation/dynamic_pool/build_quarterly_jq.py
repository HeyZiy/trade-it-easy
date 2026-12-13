"""生成季度池对照、Issue #6、#9 和 #10 的独立聚宽研究 Notebook 脚本。"""
import inspect
from pathlib import Path

from . import liquidity, quarterly, risk, universe, volatility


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


def render(execution=False, *, include_all=False, volatility_study=False):
    include_all = include_all or volatility_study
    execution = execution or include_all
    # 与 Notebook 共用全局接口，通配导入后显式恢复内置归约函数。
    source = inspect.getsource(quarterly)
    core = source[source.index("# 标准化"):source.index("def local_data")]
    if include_all:
        core += inspect.getsource(quarterly.select) + "\n" + inspect.getsource(quarterly.execute)
    else:
        core += source[source.index("def select"):source.index("def run(")]
    module = Path(__file__).parents[2] / "etf" / "etf_pool.py"
    helper = module.read_text(encoding="utf-8")
    helper = helper[helper.index("from jqdata import *"):helper.index("def average_money")]
    config = (f"START, END = {quarterly.START!r}, {quarterly.END!r}\n"
              f"POOL = {[] if execution else list(quarterly.POOL)!r}\n"
              "import math\nfrom builtins import all, any, min, max, sum, sorted, abs, round\n"
              "from typing import Sequence\nLOOKBACK_DAYS = 20\n")
    parts = [
        "# 由 python -m research.studies.rotation.dynamic_pool.build_quarterly_jq 生成。整份复制到聚宽研究 Notebook。",
        helper, "from pathlib import Path\nimport numpy as np", config,
        inspect.getsource(quarterly.trend_slope), core,
        inspect.getsource(checked_volume), inspect.getsource(jq_data),
    ]
    if execution:
        parts.append("from functools import lru_cache\nfrom types import SimpleNamespace\n"
                     "from zipfile import ZipFile, ZIP_DEFLATED\n"
                     "q = SimpleNamespace(CAPITAL=CAPITAL, MIN_AMOUNT=MIN_AMOUNT, "
                     "trend_slope=trend_slope, execute=execute)\n"
                     f"PARTICIPATION = {risk.PARTICIPATION!r}\nLOOKBACK = {risk.LOOKBACK!r}\n"
                     f"DAILY_LIMIT = {risk.DAILY_LIMIT!r}\n")
        parts.extend(inspect.getsource(fn) for fn in (
            liquidity.plan, liquidity.prepare_market, liquidity.replay, risk.performance,
            risk.drawdown_windows, universe.equal_weights, universe.save_tables))
        if volatility_study:
            parts.insert(0, "# Issue #10 · 波动率准入与排名。运行后下载 rotation_volatility_jq.zip。")
            parts.extend(inspect.getsource(fn) for fn in (
                universe.universe_pools, risk.risk_weights, risk.allocator, volatility.QuoteRow, volatility.scaled_order,
                volatility.entry_filter, volatility.prepare_signals, volatility.run_volatility))
            parts.append("""if 'universe_source' in globals():
    print('复用 #9 同一内核中的历史名单和行情')
    volatility_source = universe_source
else:
    volatility_cache = {}
    volatility_source = jq_data(execution=True, include_all=True, frame_cache=volatility_cache)
run_volatility(volatility_source, 'rotation_volatility_jq')""")
        elif include_all:
            parts.insert(0, "# Issue #9 · E1 和 F 只改变经济类别准入。运行后下载 rotation_universe_jq.zip。")
            parts.extend([inspect.getsource(universe.universe_pools), inspect.getsource(universe.run_universe),
                          "universe_cache = {}",
                          "universe_source = jq_data(execution=True, include_all=True, frame_cache=universe_cache)",
                          "run_universe(universe_source, 'rotation_universe_jq')"])
        else:
            parts.insert(0, "# Issue #6 · E、E1、R2 共用历史季度名单。运行后下载 rotation_risk_jq.zip。")
            parts.extend(inspect.getsource(fn) for fn in (risk.risk_weights, risk.allocator, run_risk))
            parts.extend(["risk_source = jq_data(execution=True)",
                          "run_risk(risk_source, 'rotation_risk_jq')"])
    else:
        parts.extend([inspect.getsource(quarterly.run), "run(jq_data, 'rotation_quarterly_de_jq')"])
    program = "\n".join(parts)
    name = "volatility" if volatility_study else "universe" if include_all else "risk" if execution else "quarterly"
    compile(program, name + "_jq.py", "exec")
    return program


def main():
    for name, program in [("quarterly_jq.py", render()), ("risk_jq.py", render(True)),
                          ("universe_jq.py", render(include_all=True)),
                          ("volatility_jq.py", render(volatility_study=True))]:
        target = Path(__file__).with_name(name)
        target.write_text(program, encoding="utf-8")
        print(target)


if __name__ == "__main__":
    main()
