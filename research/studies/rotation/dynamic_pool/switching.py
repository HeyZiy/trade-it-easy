"""Issue #11。按 V1 实际成交识别替换，比较两只基金从同一开盘起算的收益。"""
from zipfile import ZipFile

import numpy as np
import pandas as pd

from .liquidity import RESULTS
from .quarterly import ROOT
from .review_jq import read

OUT = RESULTS / "switching"
DATA = ROOT / "research/data/etf_daily_ad"
HORIZONS = (1, 3, 5, 10, "next")


def read_v1(source):
    with ZipFile(source) as z:
        pools, ranks, accounts, trades = [read(z.open(name + ".csv"))
                                         for name in ("pools", "rankings", "accounts", "trades")]
    def select(df):
        return df[(df.scenario == "open") & (df.variant == "V1")]
    pools = pools[pools.F]
    members = {k: set(rows.code) for k, rows in pools.groupby("asof")}
    scores = {k: dict(zip(rows.code, rows.score)) for k, rows in ranks.groupby("date")}
    return select(accounts).set_index("date"), select(trades), members, scores


def exit_reason(code, members, scores):
    if code not in members:
        return "pool"
    return "rank" if code in scores else "trend"


def identify(path, trades, members, scores):
    """每个清仓标的一行。收盘信号使用当日生效的名单，次日实际持仓确认成交。"""
    fills = trades.set_index(["date", "code"]).value.to_dict()
    change = np.flatnonzero(path.held.ne(path.held.shift(fill_value="")))
    for j, i in enumerate(change):
        prev, date = path.index[i-1:i+1]
        before, after = (set(h.split()) for h in path.held.iloc[i-1:i+1])
        sold, bought = before - after, after - before
        signal = path.iloc[i-1]
        book = scores.get(prev, {})
        candidate = members[signal.signal_asof]
        for old in sorted(sold):
            new = next(iter(bought)) if len(bought) == len(sold) == 1 else ""
            row = dict(signal=prev, date=date, old=old, new=new, sold=len(sold), bought=len(bought),
                       reason=exit_reason(old, candidate, book), old_score=book.get(old, np.nan),
                       next_date=path.index[change[j+1]] if j+1 < len(change) else "")
            if new:
                sale, buy = -fills[date, old], fills[date, new]
                if sale <= 0 or buy <= 0 or new not in candidate:
                    raise ValueError(f"{date} 换仓成交与信号不符")
                # 等额持有两只基金作比较。只扣当次换仓两条腿的实际费率。
                cost = max(.0002, 5 / sale) + max(.0002, 5 / buy)
                # 已持仓且前一日不在正分簿时，不能推断旧斜率的数值。
                prior = scores.get(path.index[i-2], {}).get(old, np.nan) if i >= 2 else np.nan
                row.update(new_score=book[new], gap=book[new]-row["old_score"], cost=cost,
                           prior_score=prior, change=row["old_score"]-prior)
            yield row


def load_bars(codes):
    calendar = pd.read_csv(DATA / "wide_close.csv", usecols=["date"]).date
    calendar = calendar[calendar >= "2015-01-01"].reset_index(drop=True)
    frames = {}
    for c in sorted(codes):
        file = DATA / "etf_daily" / (c + ".csv")
        if file.exists():
            bars = pd.read_csv(file, index_col="date")
            frames[c] = bars[bars.quality == "ok"].reindex(calendar)
    return calendar, frames


def correlation(old, new):
    ret = np.diff(np.log([old, new]), axis=1)
    ret = ret[:, np.isfinite(ret).all(axis=0)]
    if ret.shape[1] < 100 or ret.std(axis=1).min() == 0:
        return np.nan
    return np.corrcoef(ret)[0, 1]


def evaluate(exits, calendar, frames, end):
    """相关性/斜率变化截至信号日。终点为交易日开盘，缺价及样本尾部不外推。"""
    opens = {c: bars.hfq_open.values for c, bars in frames.items()}
    marks = {c: bars.hfq_close.ffill().values for c, bars in frames.items()}
    locations = {date: i for i, date in enumerate(calendar)}
    rows = []
    for r in exits[exits.new != ""].itertuples():
        if r.old not in opens or r.new not in opens:
            continue
        i = locations[r.date]
        if calendar[i-1] != r.signal:
            raise ValueError(f"{r.date} 非次日执行")
        old, new = opens[r.old], opens[r.new]
        if not (old[i] > 0 and new[i] > 0):
            continue
        corr = correlation(marks[r.old][i-121:i], marks[r.new][i-121:i])
        row = dict(date=r.date, old=r.old, corr120=corr)
        for h in HORIZONS:
            j = locations.get(r.next_date) if h == "next" else i+h
            if j is None or j > locations[end] or not (old[j] > 0 and new[j] > 0):
                continue
            keep, switch = old[j]/old[i]-1, new[j]/new[i]-1
            row.update({f"keep_{h}": keep, f"switch_{h}": switch, f"net_{h}": switch-keep-r.cost})
        rows.append(row)
    return exits.merge(pd.DataFrame(rows), on=["date", "old"], how="left", validate="1:1")


def summarize(events):
    rank = events[events.reason == "rank"]
    groups = {"rank": rank, "trend": events[events.reason == "trend"], "pool": events[events.reason == "pool"],
              "gap_small": rank[rank.gap <= rank.cost], "gap_large": rank[rank.gap > rank.cost],
              "weakening": rank[rank.change < 0], "strengthening": rank[rank.change >= 0],
              "similar": rank[rank.corr120 > .8], "different": rank[rank.corr120 <= .8],
              "through_2023": rank[rank.date < "2024"], "since_2024": rank[rank.date >= "2024"]}
    for name, part in groups.items():
        for horizon in HORIZONS:
            sample = part.dropna(subset=[f"net_{horizon}"])
            net = sample[f"net_{horizon}"]
            yield dict(group=name, horizon=horizon, n=len(net), keep=sample[f"keep_{horizon}"].mean(),
                       switch=sample[f"switch_{horizon}"].mean(), mean=net.mean(), median=net.median(),
                       win=(net > 0).mean(), cost=sample.cost.mean())


def main():
    OUT.mkdir(exist_ok=True)
    for label, zipfile in [("local", "volatility.zip"), ("jq", "volatility_jq/rotation_volatility_jq.zip")]:
        path, trades, members, scores = read_v1(RESULTS / zipfile)
        exits = pd.DataFrame(identify(path, trades, members, scores))
        calendar, frames = load_bars(set(trades.code))
        events = evaluate(exits, calendar, frames, path.index[-1])
        stats = pd.DataFrame(summarize(events))
        events.to_csv(OUT / f"{label}_events.csv", index=False)
        stats.to_csv(OUT / f"{label}_horizons.csv", index=False)
        print(label, events.groupby("reason").agg(exits=("old", "size"), pairs=("cost", "count")))
        print(stats[stats.horizon.isin([1, "next"])].round(5).to_string(index=False))


if __name__ == "__main__":
    main()
