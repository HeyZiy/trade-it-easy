import ast
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock
from zipfile import ZipFile

import numpy as np
import pandas as pd
import pytest

from research.studies.rotation.dynamic_pool import attribution, build_quarterly_jq, universe
from research.studies.rotation.dynamic_pool import quarterly as q


@pytest.fixture
def notebook(monkeypatch, tmp_path):
    # 模拟 Notebook 注入行情接口，jqdata 模块只导出 finance 和 query 等名字。
    module = ModuleType("jqdata")
    module.finance = SimpleNamespace(FUND_INVEST_TARGET=MagicMock(), run_query=lambda _: pd.DataFrame())
    module.finance.FUND_INVEST_TARGET.pub_date.__le__.return_value = True
    module.query = MagicMock()
    module.any, module.all, module.sum, module.max = np.any, np.all, np.sum, np.max
    module.log = np.log  # 聚宽研究环境的 log 是 NumPy 对数函数
    monkeypatch.setitem(sys.modules, "jqdata", module)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def notebook_program(execution=False, *, include_all=False, volatility_study=False):
    name = "universe_jq.py" if include_all else "risk_jq.py" if execution else "quarterly_jq.py"
    if volatility_study:
        name = "volatility_jq.py"
    program = Path(build_quarterly_jq.__file__).with_name(name).read_text(encoding="utf8")
    assert program == build_quarterly_jq.render(execution, include_all=include_all,
                                                volatility_study=volatility_study)
    # 只限定脚本使用的 API，本地新版 pandas 内部仍需要 to_numpy。
    tree = ast.parse(program, feature_version=(3, 6))
    assert not any(isinstance(node, ast.Attribute) and node.attr == "to_numpy"
                   for node in ast.walk(tree))
    return program


def test_notebook_uses_global_apis_and_one_fund_snapshot(notebook):
    dates = pd.bdate_range("2015-01-01", "2015-12-31").append(pd.DatetimeIndex([q.START, q.END]))
    calls = []

    def funds(types, date):
        calls.append(date)
        return pd.DataFrame([dict(type="lof" if c == "501018" else "etf", display_name=c)
                             for c in q.POOL], index=list(q.POOL))

    def prices(symbol, fields, **kwargs):
        return pd.DataFrame({f: 5e7 if f == "money" else np.linspace(1, 2, len(dates))
                             for f in fields}, index=dates)

    exec(notebook_program(), dict(get_trade_days=lambda **kw: dates, get_price=prices, get_all_securities=funds))
    assert calls == ["2015-12-31", q.START]
    output = notebook / "rotation_quarterly_de_jq"
    assert set(pd.read_csv(output / "summary.csv").variant) == set(q.LABELS)
    pools = pd.read_csv(output / "pools.csv")
    assert pools.loc[pools.code == 501018, "B"].tolist() == [True, True]


def test_risk_notebook_shared_history_independent_accounts_and_zip(notebook):
    dates = pd.bdate_range("2015-01-01", "2015-12-31").append(
        pd.DatetimeIndex([q.START, "2016-01-05", "2016-01-06", q.END]))
    calls = []

    def funds(types, date):
        calls.append(date)
        rows = pd.DataFrame({"type": ["etf", "lof"], "display_name": ["沪深300ETF", "原油"]},
                            index=["510300.XSHG", "501018.XSHG"])
        return rows if date == "2015-12-31" else rows.iloc[:1]

    def prices(symbol, fields, fq, **kw):
        assert kw["skip_paused"]
        oil = symbol.startswith("501018")
        px = np.ones(len(dates))
        px[-4:] = 1.25 if oil else 1.1
        if fq == "pre":
            return pd.DataFrame({"open": 2*px, "close": 2*px}, index=dates)
        assert fq is None
        qty = np.full(len(dates), 1.5e7 if oil else 5e7)
        if oil:
            qty[-3] = 100  # 首次拟买入时全天仅成交 100 份
        raw = pd.DataFrame(dict(open=px, high=px+.01, low=px-.01, money=px*qty,
                                volume=qty/100 if oil else qty), index=dates)
        return raw[fields]

    ns = dict(get_trade_days=lambda **kw: dates, get_price=prices, get_all_securities=funds)
    exec(notebook_program(True), ns)
    assert calls == ["2015-12-31", "2016-01-06"]
    with ZipFile(notebook / "rotation_risk_jq.zip") as archive:
        assert set(archive.namelist()) == {f"{x}.csv" for x in (
            "pools", "rankings", "accounts", "trades", "summary", "drawdowns")}
        accounts = pd.read_csv(archive.open("accounts.csv"), keep_default_na=False)
        summary = pd.read_csv(archive.open("summary.csv"))
        trades = pd.read_csv(archive.open("trades.csv"), dtype={"code": str})
    assert set(summary.variant) == {"E", "E1", "R2"} and len(summary) == 6
    e, e1, r2 = [accounts[accounts.variant == k].reset_index(drop=True) for k in ("E", "E1", "R2")]
    assert e.next_target.iloc[0] == "510300"
    assert e1.next_target.iloc[0] == r2.next_target.iloc[0] == "501018 510300"
    assert e1.next_minimum.iloc[0] == 1e7
    assert e1.event.tolist() == ["hold", "blocked", "trade", "hold"]
    assert r2.cash.iloc[2] > e1.cash.iloc[2]
    assert r2.next_target.iloc[-1] == "510300"
    buy = trades[(trades.code == "501018") & (trades.variant == "E1")].iloc[0]
    assert buy.volume_share == pytest.approx(buy.value / 1.25 / 1.5e7)

    ns["get_all_securities"] = lambda types, date: funds(types, date) if date == calls[0] else None
    with pytest.raises(ValueError, match="历史基金名单为空"):
        ns["jq_data"](execution=True)


def test_universe_retains_known_index_group_when_representative_changes():
    dates = pd.bdate_range(end="2024-04-02", periods=160)
    names = {"a": ("大盘甲", "沪深300", "X"), "b": ("大盘乙", "上证50", "Y"),
             "c": ("另一简称", None, "X"), "d": ("行业甲", None, "Z"),
             "e": ("行业乙", None, "W"), "f": ("无指数", None, None)}
    # 同涨同跌。c 比 a 更活跃，接替 X 后仍须和同组 Y 比较；d、e 不互相淘汰。
    frames = {c: pd.DataFrame({"hfq_close": np.arange(1., 161.), "amount": amount}, index=dates)
              for c, amount in zip(names, (4e7, 5e7, 6e7, 7e7, 8e7, 9e7))}
    audit = universe.universe_pools(dates, dates[-2:], frames, lambda _: names).set_index("code")
    assert set(audit[audit.E1].index) == {"b"}
    assert set(audit[audit.F].index) == {"c", "d", "e"}
    assert audit.at["a", "F_reason"] == "同指数 c"
    assert audit.at["b", "F_reason"] == "同组高相关 c"
    assert audit.at["f", "F_reason"] == "无指数标识"


def test_universe_notebook_expands_only_mapped_etfs_and_uses_historical_keys(notebook):
    dates = pd.bdate_range("2015-01-01", "2015-12-31").append(
        pd.DatetimeIndex([q.START, "2016-01-05", "2016-01-06", q.END]))
    names = {"510300": "沪深300ETF", "501018": "原油", "512480": "半导体",
             "512760": "芯片ETF", "159001": "货币ETF", "555555": "无映射ETF"}
    funds = pd.DataFrame([dict(type="lof" if c == "501018" else "etf", display_name=n)
                          for c, n in names.items()], index=list(names))
    sys.modules["jqdata"].finance.run_query = lambda _: pd.DataFrame([
        dict(code=c, traced_index_code=c, traced_index_name=None, end_date=None,
             start_date="2014-01-01", pub_date="2016-01-05" if c == "512760" else "2014-01-01")
        for c in ("512480", "512760", "159001")])
    queried = []

    def prices(symbol, fields, fq, **kw):
        queried.append(symbol)
        px = np.ones(len(dates))
        px[-4:] += {"510300": .01, "501018": .02, "512480": .04, "512760": .06}[symbol]
        raw = pd.DataFrame(dict(open=px, close=px, high=px+.01, low=px-.01,
                                money=px*5e7, volume=5e7), index=dates)
        return raw[fields]

    ns = dict(get_trade_days=lambda **kw: dates, get_price=prices, get_all_securities=lambda *a, **kw: funds)
    exec(notebook_program(include_all=True), ns)
    assert set(queried) == {"510300", "501018", "512480", "512760"}
    with ZipFile(notebook / "rotation_universe_jq.zip") as archive:
        accounts = pd.read_csv(archive.open("accounts.csv"), keep_default_na=False)
        pools = pd.read_csv(archive.open("pools.csv"), dtype={"code": str})
        summary = pd.read_csv(archive.open("summary.csv"))
    assert pools[pools.code == "512760"].F.tolist() == [False, True]
    assert set(summary.variant) == {"E1", "F"} and len(summary) == 4
    e, f = [accounts[accounts.variant == k] for k in ("E1", "F")]
    assert e.held.iloc[1] == "501018 510300"
    assert f.held.iloc[1] == "501018 512480"
    assert f.next_target.iloc[-1] == "512760 512480"
    assert f.ungrouped_targets.tolist() == [1, 1, 1, 2]
    assert f.signal_asof.tolist() == ["2015-12-31"] * 3 + ["2016-01-06"]
    assert e.next_minimum.iloc[0] == f.next_minimum.iloc[0] == 1e7
    assert f.next_weights.iloc[-1] == "512760=0.500000 512480=0.500000"


def test_volatility_notebook_standalone_and_reusing_universe_source(notebook):
    dates = pd.bdate_range("2015-01-01", "2015-12-31").append(
        pd.DatetimeIndex([q.START, "2016-01-05", "2016-01-06", q.END]))
    funds = pd.DataFrame({"type": ["etf", "etf", "lof"], "display_name": ["沪深300ETF", "黄金ETF", "原油"]},
                         index=["510300", "518880", "501018"])
    calls = []

    def prices(symbol, fields, fq, **kw):
        calls.append(symbol)
        px = np.ones(len(dates))
        px[-4:] += {"510300": .12, "518880": .05, "501018": .02}[symbol]
        frame = pd.DataFrame(dict(open=px, close=px, high=px+.01, low=px-.01,
                                  money=px*1e8, volume=1e8), index=dates)
        return frame[fields]

    ns = dict(get_trade_days=lambda **kw: dates, get_price=prices, get_all_securities=lambda *a, **kw: funds)
    program = notebook_program(volatility_study=True)
    exec(program, ns)
    assert len(calls) == 6
    with ZipFile(notebook / "rotation_volatility_jq.zip") as archive:
        paths = pd.read_csv(archive.open("accounts.csv"), keep_default_na=False)
        table = pd.read_csv(archive.open("summary.csv"))
        ranks = pd.read_csv(archive.open("rankings.csv"), dtype={"code": str})
    assert set(table.scenario) == {"open", "vwap", "capacity", "capital_300k", "nav_control"}
    assert {"E1", "F", "V1", "V2", "V3", "F_R2", "V1_R2"} <= set(table.variant)
    entry = paths[(paths.scenario == "open") & (paths.date == "2016-01-05")].set_index("variant")
    assert entry.at["F", "held"] == "510300 518880"
    assert entry.at["V1", "held"] == "501018 518880"
    assert entry.at["V1_R2", "held"] == "501018 518880"
    assert ranks.loc[ranks.code.eq("510300"), "sigma20"].iloc[0] == pytest.approx(.12/np.sqrt(20))
    scaled = table[(table.scenario == "capital_300k") & (table.end == q.END) & (table.variant == "V1")]
    assert scaled["2016"].iloc[0] == pytest.approx(scaled.final.iloc[0]/300000 - 1)
    ns["universe_source"] = ns["volatility_source"]
    exec(program, ns)
    assert len(calls) == 6


def test_quarterly_same_index_then_exposure():
    rows = [dict(code=c, index_key=key, group=group, money=money,
                 B=money > 0, C=False, D=False)
            for c, key, group, money in [
                ("a", "1", "x", 50), ("b", "2", "x", np.nan),
                ("c", "1", "x", 100), ("d", "3", "x", 80), ("e", "4", "y", 70)]]
    corr = pd.DataFrame(.95, index=list("abcde"), columns=list("abcde"))
    q.select(rows, corr)
    assert [r["code"] for r in rows if r["C"]] == ["c", "d", "e"]
    assert [r["code"] for r in rows if r["D"]] == ["c", "e"]


def test_quarterly_uses_previous_quarter_cutoff():
    dates = pd.bdate_range(end="2024-04-02", periods=160)
    days = dates[-3:]
    data = pd.DataFrame({"hfq_close": np.arange(1.,161.), "amount": 4e7}, index=dates)
    data.loc[days[1]:, "amount"] = 0
    calls = []

    def inventory(date):
        calls.append(date)
        return {"510300": ("300", "沪深300", "000300")}

    pools, _ = q.build_pools(dates, days, {"510300": data}, inventory)
    assert calls == [dates[-4], dates[-3]]
    assert pools[days[-1]]["D"] == ["510300"]


def test_missing_exit_blocks_purchase():
    units = {"old": 100}
    prices = {"old": np.nan, "new": 1}
    assert q.execute(5000, units, ["new"], prices, prices) == (5000, "skip")
    assert units == {"old": 100}


def test_daily_gate_keeps_quarterly_representatives_and_checks_new_buys():
    dates = pd.bdate_range(end="2024-04-02", periods=160)
    names = {"510300": ("300", "沪深300", "000300"),
             "159919": ("300", "沪深300", "000300"),
             "501018": ("oil", "原油", "oil")}
    frames = {c: pd.DataFrame({"hfq_close": np.arange(1.,161.), "amount": amt}, index=dates)
              for c, amt in zip(names, (4e7, 2e7, 1e7))}
    pools, _ = q.build_pools(dates, dates[-2:], frames, lambda _: names)
    pool = pools[dates[-1]]
    assert pool["D"] == ["510300"]
    assert set(pool["E"]) == {"510300", "501018"}
    money = {"510300": np.nan, "501018": 3e7}
    assert q.eligible_for_entry(pool["E"], {}, money) == ["501018"]
    units = {"510300": 100}
    assert set(q.eligible_for_entry(pool["E"], units, money)) == set(pool["E"])
    prices = dict.fromkeys(pool["E"], 1.)
    q.execute(10000, units, pool["E"], prices, prices, money)
    assert units["510300"] == 100
    assert units["501018"] > 0


def test_commodity_boundaries():
    assert all(q.category(c, "") in q.EXPOSURE for c in q.POOL)
    assert q.category("501018", "南方原油") == "原油"
    assert q.category("162411", "华宝油气") is None
    assert q.category("xxx", "黄金股ETF") is None
    assert q.category("xxx", "黄金ETF华夏") == "黄金"


def test_expansion_keeps_fixed_representative_and_reranks_both_slots():
    pools = pd.DataFrame({
        "asof": ["2025-12-31"] * 4, "code": ["a", "b", "proxy", "new"],
        "index_key": ["X", "Y", "X", "Z"], "A": [True, True, False, False],
    })
    ranks = pd.DataFrame({
        "date": ["2026-01-05"] * 4, "variant": ["A", "A", "D", "D"],
        "code": ["a", "b", "proxy", "new"], "score": [2, 1, 4, 3],
    })
    fixed, dynamic, expanded = dict(attribution.targets(ranks, pools)).values()
    assert fixed["2026-01-05"] == ["a", "b"]
    assert dynamic["2026-01-05"] == ["proxy", "new"]
    assert expanded["2026-01-05"] == ["new", "a"]


def test_replay_includes_exit_gap_and_can_skip_whole_batch():
    days = ["signal", "entry", "switch", "retry"]
    targets = {"signal": ["a"], "entry": ["b"], "switch": ["b"]}
    prices = {}
    for day, price in zip(days, [11, 10, 9, 8]):
        row = {"a": price, "b": 1}
        prices[day] = (row, row, row)
    daily, pnl = attribution.replay(days, targets, prices)
    assert daily.held.tolist() == ["", "a", "b", "b"]
    assert pnl.a.tolist() == [0, 0, -9900, 0]
    blocked, pnl = attribution.replay(days, targets, prices, {"switch": {"a": -.1}})
    assert blocked.held.tolist() == ["", "a", "a", "b"]
    assert pnl.a.tolist() == [0, 0, -9900, -9900]
