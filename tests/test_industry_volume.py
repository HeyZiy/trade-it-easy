import importlib.util
import sys
from types import ModuleType, SimpleNamespace

import pandas as pd
import pytest

from research.studies.industry_trend.volume import HERE, jq_features, local_features
from research.studies.industry_trend.crowding import indicators


def test_volume_windows_use_only_available_session_closes():
    amounts = pd.DataFrame({"a": [1.] * 20 + [2.] * 20 + [4.] * 20 + [1000.]})
    prices = pd.DataFrame({"a": [1., 2.] * 30 + [10.]})
    data = local_features(amounts, prices, amounts / 100)
    assert [data["amount_" + k].at[59, "a"] for k in ("old", "mid", "recent")] == [1., 2., 4.]
    assert data["week"].at[59, "a"] == pytest.approx(4 / 3.5)
    assert data["share_recent"].at[59, "a"] == pytest.approx(.04)
    assert data["up_down"].at[59, "a"] == pytest.approx((70 / 30) / (69 / 29))


@pytest.fixture
def exporter(monkeypatch):
    monkeypatch.setitem(sys.modules, "jqdata", ModuleType("jqdata"))
    spec = importlib.util.spec_from_file_location("shares", HERE / "industry_shares_jq.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_export_import_share_and_coverage(exporter, tmp_path):
    assert len(exporter.DATES) == 105
    days = pd.bdate_range(end="2025-07-11", periods=61)
    codes = ["600001.XSHG", "000001.XSHE"]
    bars = pd.DataFrame({"code": [codes[0]] * 61 + [codes[1]] * 61,
                         "time": list(days) * 2, "money": [10.] + [1.] * 20 + [2.] * 20 + [3.] * 81,
                         "close": list(range(100, 161)) + list(range(160, 99, -1)),
                         "paused": 0})
    sectors = {c: {"sw_l1": {"industry_code": "801010", "industry_name": "L1"},
                   "sw_l2": {"industry_code": str(801011 + i), "industry_name": "L2"}}
               for i, c in enumerate(codes)}
    output = tmp_path / "shares.csv"
    def write(_, text, append):
        with output.open("a" if append else "w", encoding="utf-8") as f:
            f.write(text)

    exporter.g = SimpleNamespace()
    exporter.set_option = exporter.run_daily = lambda *a, **k: None
    exporter.get_trade_days = lambda **k: days
    exporter.get_all_securities = lambda *a, **k: pd.DataFrame({"start_date": days[0]}, index=codes)
    exporter.get_industry = lambda batch, date: sectors
    exporter.get_price = lambda *a, **k: bars.copy()
    exporter.log = SimpleNamespace(info=lambda text: None, warn=lambda text: None)
    exporter.write_file = write
    exporter.initialize(None)
    exporter.observe(SimpleNamespace(current_dt=days[-1]))
    signals = pd.DataFrame({"origin": [days[-1]], "code": ["ETF"]})
    pool = pd.DataFrame({"l1_code": ["801010.SI"], "l2_code": ["801011.SI"]}, index=["ETF"])
    jq_features(output, signals, pool, extended=True)
    assert signals.jq_l1_old.iloc[0] == pytest.approx(1.)
    assert signals.jq_l2_old.iloc[0] == pytest.approx(.25)
    assert signals.jq_l2_mid.iloc[0] == pytest.approx(.4)
    assert signals.jq_l2_recent.iloc[0] == pytest.approx(.5)
    assert signals.jq_l1_above60.iloc[0] == .5
    assert signals.jq_l2_above60.iloc[0] == 1.
    assert signals.jq_l2_down_recent.iloc[0] == 0
    assert pd.isna(signals.jq_l2_impact_recent.iloc[0])
    raw = pd.read_csv(output)
    declining = raw[raw.industry.eq(801012)].iloc[0]
    assert declining.down_recent == 20 and declining.down_old == 40
    assert declining.impact_old < declining.impact_recent
    assert declining.impact_recent == pytest.approx(sum(1 / i for i in range(101, 121)) * 1e8 / 60)
    raw.loc[raw.level.eq("l2"), "coverage"] = .97
    raw.to_csv(output, index=False)
    with pytest.raises(ValueError, match="l2"):
        jq_features(output, signals, pool)


def test_rolling_impact_and_spread_exclude_future_data():
    close = pd.DataFrame({"a": [100., 99.] * 90 + [300.]})
    amount = pd.DataFrame({"a": [1e8] * 160 + [5e7] * 21})
    values = indicators(close, amount)
    assert values["impact_recent"].iloc[179, 0] == pytest.approx(.02)
    assert values["impact_old"].iloc[179, 0] == pytest.approx(.01)
    assert values["down_days"].iloc[179, 0] == 10
    assert values["spread_limit"].iloc[-1, 0] == pytest.approx(values["spread"].iloc[:-1, 0].quantile(.9))
    assert values["spread"].iloc[-1, 0] > values["spread_limit"].iloc[-1, 0]
