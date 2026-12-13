import numpy as np
import pandas as pd
import pytest

from research.studies.rotation.dynamic_pool import liquidity, review_volatility, volatility


def test_holding_periods_keep_remaining_position_and_exclude_unfinished_entries():
    path = pd.DataFrame({"held": ["a b", "a c", "a b", "b"]},
                        index=["Thu", "Fri", "Mon", "Tue"])
    assert list(review_volatility.holding_periods(path)) == [
        dict(code="b", entry="Thu", exit="Fri", days=1),
        dict(code="c", entry="Fri", exit="Mon", days=1),
        dict(code="a", entry="Thu", exit="Tue", days=3),
    ]


def test_scaled_score_uses_positive_trend_per_unit_of_risk_with_code_tie_break():
    scores = dict(b=.01, a=.005, large=.012, flat=.1, missing=.1, down=-.1)
    sigma = dict(a=.005, b=.01, large=.024, flat=0., missing=np.nan, down=.02)
    assert volatility.scaled_order(scores, sigma) == ["a", "b", "large"]


def test_entry_filter_keeps_held_for_ranking_but_blocks_topup_and_later_reentry():
    def day(date, ranked):
        def values(x):
            return dict.fromkeys("abc", x)
        return (date, (ranked, {}), values(1.), values(1.), values(1.), values(1.),
                values(1e8), values(1e8), values(0.), values(1e8))

    # a 在准入边界入选，随后波动升高。b 退出后 a 仍可持有，不能加仓。
    orders = [["a", "b"], ["a"], [], ["a", "b", "c"], ["a", "b", "c"]]
    market = [day(i, order) for i, order in enumerate(orders)]
    sigma = {i: dict(a=.02 if i == 0 else .021, b=.01, c=.01) for i in range(len(market))}
    gate = volatility.entry_filter(dict.fromkeys(sigma, .02), sigma)
    path, trades = liquidity.replay(market, .005, buy_filter=gate)
    assert path.held.tolist() == ["", "a b", "a", "", "b c"]
    assert path.cash.iloc[2] > 49000
    assert trades[trades.code == "a"].date.tolist() == [1, 3]
    assert trades.avg_amount.eq(1e8).all()


def test_control_nav_only_sets_entry_threshold_and_never_funds_orders():
    quote = {"a": 1.}
    money = {"a": 3e7}
    market = [(i, (["a"], {}), quote, quote, quote, quote, money, money, {"a": 0.}, money)
              for i in range(3)]
    path, trades = liquidity.replay(market, .005, initial_cash=100000.,
                                    entry_nav={0: 300000., 1: 120000., 2: 120000.})
    assert path.next_minimum.tolist() == [6e7, 2.4e7, 2.4e7]
    assert path.held.tolist() == ["", "", "a"]
    assert path.cash.iloc[:2].tolist() == [100000., 100000.]
    assert trades.value.tolist() == [99900.]


def test_review_checks_topup_against_prior_signal_even_if_volatility_falls_on_fill_day():
    keys = dict(scenario="open", variant="V1")
    accounts = pd.DataFrame(dict(**keys, date=[1, 2], held="a", target=["", "a b"],
                                 next_target="a b", next_minimum=1e7, buy_limit=.02))
    trades = pd.DataFrame([dict(**keys, date=2, code="a", value=4000., avg_amount=3e7, minimum=1e7)])
    ranks = pd.DataFrame(dict(date=[1, 2], code="a", score=.005, sigma20=[.021, .01],
                              sigma60=.01, avg_amount=3e7))
    with pytest.raises(ValueError, match="超过前一日波动率上限"):
        review_volatility.verify_buys(accounts, trades, ranks)
    ranks.loc[0, "sigma20"] = .02
    assert review_volatility.verify_buys(accounts, trades, ranks).topup.tolist() == [True]


def test_sigma_uses_signal_close_and_no_later_data():
    calendar = pd.bdate_range(end="2024-04-03", periods=140)
    days = calendar[-3:]
    pools = pd.DataFrame([dict(asof=str(calendar[-4].date()), code="a", group="", F=True, E1=True)])
    bars = pd.DataFrame(dict(open=1., high=1., low=1., hfq_open=1., hfq_close=1.,
                             amount=1e8, volume=1e8), index=calendar)
    bars.loc[days[0], "hfq_close"] = 1.1
    def signal():
        return volatility.prepare_signals(calendar, days, {"a": bars}, pools)[2][20][str(days[0].date())]["a"]
    before = signal()
    bars.loc[days[1], "hfq_close"] = 5.
    assert np.isclose(before, .1 / np.sqrt(20))
    assert signal() == before
