"""Issue #9。用同一套季末快照和日线比较 E1 与取消经济类别准入的 F。"""
import re
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import numpy as np
import pandas as pd

from .liquidity import RESULTS, prepare_market, replay
from .quarterly import END, EXPOSURE, ROOT, START, category, select
from .risk import PARTICIPATION, drawdown_windows, performance


def universe_pools(calendar, days, frames, inventory_at):
    close = pd.DataFrame({c: f.hfq_close for c, f in frames.items()}).reindex(calendar)
    amount = pd.DataFrame({c: f.amount for c, f in frames.items()}).reindex(calendar)
    audit = []
    for first in days[~days.to_period("Q").duplicated()]:
        i = calendar.get_loc(first)
        if i < 121:
            raise ValueError("首季历史不足")
        date = calendar[i-1]
        inventory = inventory_at(date)
        history = close.iloc[:i].count()
        money = amount.iloc[i-20:i].mean(skipna=False).fillna(0.)
        # 同指数换代表后保留该指数原有的相关性分组。只使用当季可见的映射。
        groups = {}
        for _, token, key in inventory.values():
            if token and key:
                groups.setdefault(key, set()).add(EXPOSURE[token])
        rows = []
        for code, (name, token, key) in sorted(inventory.items()):
            matched = groups.get(key, set())
            group = EXPOSURE.get(token)
            if not group and len(matched) == 1:
                group = next(iter(matched))
            rows.append(dict(asof=str(date.date()), code=code, name=name, index_key=key,
                             original=bool(token), group=group, history=history.get(code, 0),
                             missing=code not in frames and bool(key), money=money.get(code, 0.)))
        grouped = [r["code"] for r in rows if r["group"] and r["history"] >= 120]
        corr = np.log(close.iloc[i-121:i][grouped]).diff().iloc[1:].corr(min_periods=100)
        for label in ("E1", "F"):
            candidates = []
            for row in rows:
                reason = ("白名单外" if label == "E1" and not row["original"] else
                          "无指数标识" if not row["index_key"] else
                          "本地无行情" if row["missing"] else
                          "历史不足" if row["history"] < 120 else "入选")
                candidates.append(dict(row, B=reason == "入选", C=False, D=False, reason=reason))
            select(candidates, corr)
            if not any(c["D"] for c in candidates):
                raise ValueError(f"{date} {label} 无候选")
            for row, candidate in zip(rows, candidates):
                row[label] = candidate["D"]
                row[label + "_reason"] = candidate["reason"]
        audit.extend(rows)
    return pd.DataFrame(audit)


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


def run_universe(source, output):
    calendar, frames, inventory_at = source
    days = calendar[(calendar >= START) & (calendar <= END)]
    if days.empty or str(days[0].date()) != START or str(days[-1].date()) != END:
        raise ValueError("行情区间不完整")
    pools = universe_pools(calendar, days, frames, inventory_at)
    dates = pd.Series(calendar.strftime("%Y-%m-%d"))
    sessions = dates[dates.between(START, END)]
    paths, fills, ranks, records = {}, [], [], []
    for label in ("E1", "F"):
        selected = pools[pools[label]]
        quarters = {date: dict(zip(part.code, part.group.fillna("")))
                    for date, part in selected.groupby("asof")}
        print(label, len(quarters), "个季末，平均候选数", round(len(selected)/len(quarters), 2))
        bars = {}
        for code in sorted(selected.code.unique()):
            frame = frames[code].reindex(calendar)
            frame.index = dates.values
            bars[code] = frame
        rankings = []
        market, _ = prepare_market(dates, sessions, bars, quarters, rankings, stream=True)
        path, trades = replay(market, PARTICIPATION, allocation=equal_weights)
        # 季末当天仍按上一期名单打分，下一交易日收盘才使用新名单。
        cutoffs = dates.where(dates.isin(quarters)).ffill().shift(1).loc[sessions.index]
        path["signal_asof"] = cutoffs.values
        path["ungrouped_targets"] = [
            sum(not quarters[asof][c] for c in target.split())
            for asof, target in zip(path.signal_asof, path.next_target)]
        paths[label] = path
        fills.append(trades.assign(variant=label))
        columns = ["date", "rank", "code", "score", "avg_amount"]
        ranks.append(pd.DataFrame(rankings, columns=columns).assign(variant=label))
        for end in ("2025-12-31", END):
            count = path.loc[:end].ungrouped_targets
            records.append(dict(variant=label, end=end, any_ungrouped=(count > 0).sum(),
                                both_ungrouped=(count == 2).sum(),
                                **performance(path, trades, paths["E1"], end)))
    summary = pd.DataFrame(records)
    save_tables(dict(summary=summary, pools=pools, rankings=pd.concat(ranks, ignore_index=True),
                     accounts=pd.concat([p.reset_index().assign(variant=k) for k, p in paths.items()]),
                     trades=pd.concat(fills, ignore_index=True),
                     drawdowns=pd.DataFrame(list(drawdown_windows(paths)))), output)
    cols = ["variant", "end", "cagr", "drawdown", "volatility", "trade_days", "over_one_pct",
            "blocked", "skipped", "changed_holdings"]
    print(len(days), "个交易日", str(output) + ".zip")
    print(summary[cols].round(4).to_string(index=False))


def local_source():
    # #6 的 pools.csv 保存了当季全量 ETF 和三只特殊 LOF，含未通过简称筛选的指数。
    with ZipFile(RESULTS / "risk_jq/rotation_risk_jq.zip") as archive:
        pools = pd.read_csv(archive.open("pools.csv"), dtype=str, keep_default_na=False)
    directory = ROOT / "research/data/etf_daily_ad"
    calendar = pd.DatetimeIndex(pd.read_csv(directory / "wide_close.csv", usecols=["date"],
                                            parse_dates=["date"]).date)
    calendar = calendar[(calendar >= "2015-01-01") & (calendar <= END)]
    snapshots, codes = {}, set()
    for date, part in pools.groupby("asof"):
        inventory = {}
        for row in part.itertuples():
            if re.search("货币|快线|快钱", row.name):
                continue
            token = category(row.code, row.name)
            inventory[row.code] = (row.name, token, row.index_key or token)
            if token or row.index_key:
                codes.add(row.code)
        snapshots[pd.Timestamp(date)] = inventory
    frames = {}
    for code in sorted(codes):
        file = directory / "etf_daily" / (code + ".csv")
        if not file.exists():
            continue
        f = pd.read_csv(file, index_col="date", parse_dates=True)
        fields = ["open", "high", "low", "volume", "amount", "hfq_open", "hfq_close"]
        frames[code] = f.loc[f.quality == "ok", fields]
    print("有指数标识但本地缺少行情", len(codes - set(frames)), "只")
    return calendar, frames, snapshots.__getitem__


if __name__ == "__main__":
    run_universe(local_source(), RESULTS / "universe_local")
