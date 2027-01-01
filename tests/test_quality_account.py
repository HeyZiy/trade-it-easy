"""验证质量动量账户版的选股、独立持仓状态、人工成交及共享账户边界。"""

from datetime import date
import json
from pathlib import Path
from uuid import uuid4

import pandas
import pytest

from src import account_advice, portfolio_config
from src.portfolio_ledger import (
    DismissSuggestion,
    FixedClock,
    PortfolioLedger,
    RecordEvent,
    build_production_adapters,
)
from src.portfolio_ledger._store import read_ledger_raw, write_ledger_raw
from src.quality_pool import config, feeds, signal
from src.trade_fees import DEFAULT_STOCK_FEE
from test_quality_pool_state import _patch_execute_data, _patch_signal_data, env

DAY = date(2026, 10, 2)


class _CloseFeed:
    def __init__(self, prices):
        self._prices = prices

    def close_prices(self, codes, asof):
        return self._prices


@pytest.fixture
def account(env, tmp_path):
    env.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: DAY)
    path = tmp_path / "data" / "etf_account.json"
    adapters = build_production_adapters(path, clock=FixedClock(DAY), close_prices=_CloseFeed({"510300": 1}))
    ledger = PortfolioLedger.initialize(
        path,
        asof="2026-09-30",
        cash=119000,
        positions=[dict(code="510300", count=1000, price=1, strategy="core")],
        budgets={"core": 0.83, "rotation": 0.07, "quality": 0.1},
        cash_allocations={"core": 100000, "rotation": 7000, "quality": 12000},
        adapters=adapters,
    )
    ledger.reconcile({"close"}, asof="2026-10-01")
    _patch_signal_data(env)
    _patch_execute_data(env, {"600001": 10, "600002": 20, "600003": 10})
    return path


def quality(path):
    return next(s for s in PortfolioLedger(path).valuation().payload["strategies"] if s["id"] == "quality")


def event(path, side, **fields):
    ledger = PortfolioLedger(path)
    payload = dict(date=DAY.isoformat(), strategy="quality", side=side) | fields
    return ledger.apply(RecordEvent(payload, request_id=str(uuid4()), revision=ledger.snapshot().revision))


def test_plan_uses_ten_percent_budget_and_ignores_old_simulated_positions(account):
    from dashboard import dashboard_data

    old_ledger = account.with_name("trade_ledger_quality_pool.jsonl")
    old_ledger.write_text(
        json.dumps(
            {
                "date": "2026-10-01",
                "code": "600003",
                "name": "模拟旧仓",
                "side": "buy",
                "qty": 100,
                "price": 10,
                "account": "quality_pool",
            }
        ),
        encoding="utf-8",
    )
    simulated = old_ledger.read_bytes()
    initial = PortfolioLedger(account).valuation().to_dict()
    account_advice.publish_quality(DAY.isoformat(), path=account)
    row = quality(account)
    assert row["budget"] == 12000 and row["cash"] == 12000
    assert {o["code"]: o["qty"] for o in row["suggestions"]} == {"600001": 700}
    assert not row["positions"] and [e["side"] for e in row["trades"]] == ["deposit"]
    after = PortfolioLedger(account).valuation().to_dict()
    assert (after["equity"], after["cash"], after["history"]) == (initial["equity"], initial["cash"], initial["history"])
    assert old_ledger.read_bytes() == simulated
    displayed = next(s for s in dashboard_data(account.parent.parent)["strategies"] if s["id"] == "quality")
    assert displayed["account_id"] == "etf" and not displayed["positions"] and "observation" not in displayed


def test_partial_fill_consumes_only_remaining_plan_and_keeps_realized_pnl(account):
    account_advice.publish_quality(DAY.isoformat(), path=account)
    event(account, "buy", code="600001", qty=100, price=10, fee=5)
    assert next(o for o in quality(account)["suggestions"] if o["code"] == "600001")["qty"] == 600
    event(account, "buy", code="600001", qty=600, price=10, fee=5)
    assert all(o["code"] != "600001" for o in quality(account)["suggestions"])
    event(account, "sell", code="600001", qty=700, price=11, fee=5)
    event(account, "deposit", amount=1000)
    assert all(o["code"] != "600001" for o in quality(account)["suggestions"])
    assert quality(account)["pnl"] == 685
    assert quality(account)["cash"] == 13685
    assert PortfolioLedger(account).valuation().payload["cash_by_strategy"]["core"] == 100000


def test_actual_old_position_drives_exit_and_next_day_rechecks_entries(account, env):
    event(account, "buy", code="600003", qty=100, price=10, fee=0)
    env.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: date(2026, 10, 5))
    account_advice.publish_quality("2026-10-05", path=account)
    orders = quality(account)["suggestions"]
    assert orders[0]["side"] == "sell" and orders[0]["code"] == "600003"
    assert any(o["side"] == "buy" and o["cash_note"] for o in orders)
    env.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: date(2026, 10, 6))
    assert not quality(account)["suggestions"]
    account_advice.publish_quality("2026-10-06", path=account)
    orders = quality(account)["suggestions"]
    assert (orders[0]["side"], orders[0]["code"]) == ("sell", "600003")
    assert {o["code"] for o in orders if o["side"] == "buy"} == {"600001"}
    assert read_ledger_raw(account)["quality_state"]["last_signal_date"] == "2026-10-06"


def test_odd_lot_initial_position_is_sold_in_full(env, tmp_path):
    """零股来自期初真实持仓（送股/转增）；退出时整笔卖出，不留退不掉的残仓。"""
    env.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: DAY)
    path = tmp_path / "data" / "etf_account.json"
    adapters = build_production_adapters(path, clock=FixedClock(DAY), close_prices=_CloseFeed({"600003": 10}))
    ledger = PortfolioLedger.initialize(
        path,
        asof="2026-09-30",
        cash=119000,
        positions=[dict(code="600003", count=250, price=10, strategy="quality")],
        budgets={"core": 0.83, "rotation": 0.07, "quality": 0.1},
        cash_allocations={"core": 100000, "rotation": 7000, "quality": 12000},
        adapters=adapters,
    )
    ledger.reconcile({"close"}, asof="2026-10-01")
    _patch_signal_data(env)
    _patch_execute_data(env, {"600001": 10, "600002": 20, "600003": 10})

    account_advice.publish_quality(DAY.isoformat(), path=path)

    sells = [o for o in quality(path)["suggestions"] if o["side"] == "sell"]
    assert [(o["code"], o["qty"]) for o in sells] == [("600003", 250)]


def test_dry_run_does_not_write_account(account):
    before = account.read_bytes()
    report = account_advice.publish_quality(DAY.isoformat(), path=account, dry_run=True)
    assert "买入" in report
    assert account.read_bytes() == before


@pytest.mark.parametrize("has_legacy_version", [False, True])
def test_same_day_reuses_advice_and_next_day_rebuilds_it(account, env, has_legacy_version):
    account_advice.publish_quality(DAY.isoformat(), path=account)
    original = quality(account)["suggestions"]
    assert {order["code"] for order in original} == {"600001"}
    if has_legacy_version:
        old = read_ledger_raw(account)
        old["quality_signal"]["strategy_version"] = 6
        old["quality_state"]["version"] = 6
        write_ledger_raw(account, old)
    _patch_signal_data(env, universe={"600003"})

    account_advice.publish_quality(DAY.isoformat(), path=account)
    assert quality(account)["suggestions"] == original

    env.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: date(2026, 10, 5))
    assert not quality(account)["suggestions"]
    account_advice.publish_quality("2026-10-05", path=account)
    assert [order["code"] for order in quality(account)["suggestions"]] == ["600003"]
    updated = read_ledger_raw(account)
    assert "version" not in updated["quality_state"]
    assert "strategy_version" not in updated["quality_signal"]


@pytest.mark.parametrize("old_ruleset", [None, "1.1"])
def test_same_day_upgrade_rebuilds_published_advice(account, env, old_ruleset):
    day = DAY.isoformat()
    original = account_advice.publish_quality_cycle(day, path=account)
    assert original.watchlist_codes == ("600001", "600002")
    old = read_ledger_raw(account)
    if old_ruleset is None:
        old["quality_state"].pop("ruleset", None)
    else:
        old["quality_state"]["ruleset"] = old_ruleset
    write_ledger_raw(account, old)
    _patch_signal_data(env, universe={"600003"})

    fresh = account_advice.publish_quality_cycle(day, path=account)

    assert fresh.watchlist_codes == ("600003",)
    updated = read_ledger_raw(account)
    assert [order["code"] for order in updated["quality_signal"]["orders"]] == ["600003"]
    assert updated["quality_state"]["watchlist_snapshot"]["codes"] == ["600003"]
    assert updated["events"] == old["events"]


def test_same_day_upgrade_rebuilds_pending_plan(account, env):
    day = DAY.isoformat()
    old = read_ledger_raw(account)
    state = signal.empty_state()
    signal.run_signal(DAY, dry_run=True, state=state, held_codes=set(), state_writer=lambda _: None)
    assert state["pending_plan"]["selected"] == ["600001", "600002"]
    old["quality_state"] = state | {"ruleset": "1.1"}
    old["quality_signal"] = {"date": day, "issues": "名单更新中"}
    write_ledger_raw(account, old)
    _patch_signal_data(env, universe={"600003"})

    fresh = account_advice.publish_quality_cycle(day, path=account)

    assert fresh.watchlist_codes == ("600003",)
    assert "600003" in fresh.full_text


def test_holdings_preview_rechecks_without_reading_intraday_or_updating_ledger(account, env):
    day = DAY.isoformat()
    account_advice.publish_quality_cycle(day, path=account)
    event(account, "buy", code="600001", qty=100, price=10, fee=5)
    saved = account.read_bytes()
    _patch_signal_data(env, universe={"600001", "600003"})
    fetched = []
    fundamentals = feeds.fetch_fundamentals
    env.setattr(feeds, "fetch_fundamentals", lambda codes, *a, **kw:
                (fetched.append(set(codes)), fundamentals(codes, *a, **kw))[1])
    env.setattr(feeds, "fetch_execution_status", lambda *a: pytest.fail("preview used live status"))
    env.setattr(feeds, "fetch_realtime_prices", lambda *a: pytest.fail("preview used live prices"))

    text, complete = getattr(account_advice, "preview_quality", lambda *a, **kw: ("", False))(
        DAY, path=account, full_pool=False,
    )

    assert complete and "600001" in text and "600003" not in text
    assert fetched == [{"600001"}]
    assert account.read_bytes() == saved


def test_full_pool_preview_is_observation_even_with_room_to_buy(account, env):
    saved = account.read_bytes()
    env.setattr(feeds, "fetch_execution_status", lambda *a: pytest.fail("preview used live status"))

    text, complete = getattr(account_advice, "preview_quality", lambda *a, **kw: ("", False))(
        DAY, path=account, full_pool=True,
    )

    assert complete and "600001" in text and "600002" in text
    assert "仅观察" in text
    assert account.read_bytes() == saved


def test_manual_recalculate_replaces_same_day_plan_without_rewriting_events(account, env):
    day = DAY.isoformat()
    account_advice.publish_quality_cycle(day, path=account)
    old = read_ledger_raw(account)
    _patch_signal_data(env, universe={"600003"})
    outcome = account_advice.publish_quality_cycle(day, path=account, recalculate=True, publication_guard=lambda: None)

    assert not outcome.reused and outcome.changed is True
    updated = read_ledger_raw(account)
    assert [order["code"] for order in updated["quality_signal"]["orders"]] == ["600003"]
    assert updated["events"] == old["events"]


@pytest.mark.parametrize("missing", ["prices", "execution_status"])
def test_manual_recalculate_with_no_fresh_snapshots_keeps_previous_result(account, env, missing):
    day = DAY.isoformat()
    account_advice.publish_quality_cycle(day, path=account)
    saved = account.read_bytes()
    if missing == "execution_status":
        env.setattr(feeds, "fetch_execution_status", lambda *a: pandas.DataFrame())
    else:
        env.setattr(feeds, "fetch_realtime_prices", lambda *a: {})

    outcome = account_advice.publish_quality_cycle(day, path=account, recalculate=True, publication_guard=lambda: None)

    assert "实时" in outcome.issue
    assert account.read_bytes() == saved


def test_ignore_group_remains_ignored_after_cash_changes_and_same_day_rerun(account):
    account_advice.publish_quality(DAY.isoformat(), path=account)
    row = quality(account)["suggestions"][0]
    ledger = PortfolioLedger(account)
    ledger.apply(DismissSuggestion(row["id"], ledger.snapshot().revision))
    event(account, "deposit", amount=100)
    account_advice.publish_quality(DAY.isoformat(), path=account)
    assert not quality(account)["suggestions"]
    assert quality(account)["advice_status"] == "本轮建议已忽略"


def test_failure_pauses_advice_and_recovery_rebuilds_today(account, env):
    _patch_signal_data(env, fail=True)
    assert "暂停" in account_advice.publish_quality(DAY.isoformat(), path=account)
    assert not quality(account)["suggestions"]
    assert read_ledger_raw(account)["quality_state"]["signal_retry"]
    _patch_signal_data(env)
    _patch_execute_data(env, {"600001": 10, "600002": 20})
    assert "买入" in account_advice.publish_quality(DAY.isoformat(), path=account)
    assert read_ledger_raw(account)["quality_state"]["last_signal_date"] == DAY.isoformat()


def test_concurrent_account_change_rejects_plan_without_overwriting_user_event(account, env):
    original = feeds.fetch_universe

    def changing_account(day):
        event(account, "deposit", amount=100)
        return original(day)

    env.setattr(feeds, "fetch_universe", changing_account)
    with pytest.raises(ValueError, match="账户已更新"):
        account_advice.publish_quality(DAY.isoformat(), path=account)
    assert quality(account)["cash"] == 12100 and len(read_ledger_raw(account)["events"]) == 6
    assert not quality(account)["suggestions"]


def test_quality_cannot_spend_other_strategies_cash_and_budget_changes_preserve_ownership(account):
    before = PortfolioLedger(account).valuation().to_dict()
    with pytest.raises(ValueError, match="质量动量现金不足"):
        event(account, "buy", code="600001", qty=1300, price=10, fee=0)
    portfolio_config.set_budgets(account, {"core": 0.83, "rotation": 0.07, "quality": 0.1})
    assert PortfolioLedger(account).valuation().payload["cash_by_strategy"] == before["cash_by_strategy"]
    invalid = portfolio_config.example()
    invalid["budgets"]["quality"] = 0.2
    with pytest.raises(ValueError, match="100%"):
        portfolio_config.validate(invalid)


def test_missing_execution_status_blocks_buys(account, env):
    original = feeds.fetch_execution_status
    env.setattr(feeds, "fetch_execution_status", lambda codes, day: original(codes, day).iloc[:0])
    account_advice.publish_quality(DAY.isoformat(), path=account)
    assert not quality(account)["suggestions"]


def test_same_day_cash_assignment_activates_budget_plan_without_new_round(account):
    event(account, "cash_assign", cash_allocations={"core": 112000, "rotation": 7000})
    account_advice.publish_quality(DAY.isoformat(), path=account)
    assert not quality(account)["suggestions"]
    assert "分配现金" in quality(account)["advice_status"]
    event(account, "cash_assign", cash_allocations={"core": 100000, "rotation": 7000, "quality": 12000})
    assert {o["code"]: o["qty"] for o in quality(account)["suggestions"]} == {"600001": 700}


@pytest.mark.parametrize("seventh_paused", [False, True])
def test_vacancy_looks_beyond_six_when_held_rank_and_industry_block_buy(account, env, seventh_paused):
    codes = [f"60000{i}" for i in range(1, 9)]
    for code in codes[:5]:
        event(account, "buy", code=code, qty=100, price=10, fee=0)
    # 提高策略预算与现金以达到单笔开仓目标 B(V)=7500。
    portfolio_config.set_budgets(account, {"core": 0.8, "rotation": 0.05, "quality": 0.15})
    event(account, "deposit", amount=1000)
    _patch_signal_data(env, universe=set(codes))
    shared = {codes[0], codes[1], codes[5]}
    env.setattr(
        feeds,
        "fetch_industries",
        lambda requested, day: {code: "银行" if code in shared else code for code in requested},
    )
    _patch_execute_data(env, dict.fromkeys(codes, 10), suspended={codes[6]} if seventh_paused else ())

    account_advice.publish_quality(DAY.isoformat(), path=account)

    assert [(o["side"], o["code"]) for o in quality(account)["suggestions"]] == [
        ("buy", codes[7] if seventh_paused else codes[6])
    ]
    assert {p["code"] for p in quality(account)["positions"]} == set(codes[:5])


def test_cash_below_entry_budget_waits_and_skips_overpriced_lots(account, env):
    codes = [f"60000{i}" for i in range(1, 8)]
    event(account, "cash_assign", cash_allocations={"core": 105000, "rotation": 7000, "quality": 7000})
    _patch_signal_data(env, universe=set(codes))
    _patch_execute_data(env, dict.fromkeys(codes[:6], 80) | {codes[-1]: 10})

    account_advice.publish_quality(DAY.isoformat(), path=account)
    assert not quality(account)["suggestions"]
    assert "单笔开仓目标" in quality(account)["advice_status"]

    event(account, "cash_assign", cash_allocations={"core": 100000, "rotation": 7000, "quality": 12000})
    assert [(o["code"], o["qty"]) for o in quality(account)["suggestions"]] == [(codes[-1], 700)]


def test_entry_publishes_account_advice_and_reports_candidates(account, env):
    import quality_pool as entry
    from src.task_io import save_report

    from src.quality_pool import signal

    env.setattr("src.portfolio_ledger._store.DEFAULT_PATH", account)
    env.setattr("src.portfolio_ledger._ledger.DEFAULT_PATH", account)
    env.setattr("src.portfolio_ledger.DEFAULT_PATH", account)
    env.chdir(account.parent.parent)
    env.setattr(entry, "save_report", save_report)
    notices = []
    env.setattr(entry, "notify", notices.append)
    report = entry.run(DAY)
    assert "持有资格与候选" in report and "投资账户建议" in report and "买入" in report
    _, heading, table = report.partition(signal.POOL_HEADING)
    assert heading and "| 1 | 股600001（600001） |" in table
    assert heading not in notices[0] and "买入" in notices[0]
    assert entry.run(DAY).partition(heading)[2] == table
    assert table in Path("reports/quality_pool_advice_20261002.md").read_text(encoding="utf-8")
    assert not quality(account)["positions"] and len(read_ledger_raw(account)["events"]) == 5
    assert not account.with_name("trade_ledger_quality_pool.jsonl").exists()
    assert read_ledger_raw(account)["quality_state"]["pending_plan"] is None


def test_quality_shares_transfer_keeps_account_nav_and_cash(account):
    event(account, "buy", code="600001", qty=100, price=10, fee=5)
    before = PortfolioLedger(account).valuation().to_dict()
    event(account, "assign", code="600001", qty=100, from_strategy="quality", **{"strategy": "rotation"})
    after = PortfolioLedger(account).valuation().to_dict()
    assert after["equity"] == before["equity"] and after["cash_by_strategy"] == before["cash_by_strategy"]
    assert quality(account)["pnl"] == -5 and not quality(account)["positions"]


def test_entry_budget_plan_reserves_fees_and_respects_lower_budget(account, env):
    codes = {f"60000{i}" for i in range(1, 7)}
    _patch_signal_data(env, universe=codes)
    _patch_execute_data(env, dict.fromkeys(codes, 10))
    account_advice.publish_quality(DAY.isoformat(), path=account)
    orders = quality(account)["suggestions"]
    assert [(o["code"], o["qty"]) for o in orders] == [("600001", 700)]
    assert sum(o["amount"] + DEFAULT_STOCK_FEE.fee(o["amount"]) for o in orders) <= 12000
    portfolio_config.set_budgets(account, {"core": 0.83, "rotation": 0.07, "quality": 0.01})
    assert not quality(account)["suggestions"]
    assert "单笔开仓目标" in quality(account)["advice_status"]


def test_partial_fill_finishes_even_when_cash_drops_below_entry_budget(account):
    event(account, "cash_assign", cash_allocations={"core": 104000, "rotation": 7000, "quality": 8000})
    account_advice.publish_quality(DAY.isoformat(), path=account)
    assert [(o["code"], o["qty"]) for o in quality(account)["suggestions"]] == [("600001", 700)]
    event(account, "buy", code="600001", qty=200, price=10, fee=5)
    assert quality(account)["cash"] < 7500
    assert [(o["code"], o["qty"]) for o in quality(account)["suggestions"]] == [("600001", 500)]


def test_full_six_holdings_expand_to_seventh_when_budget_and_cash_cover_target(env, tmp_path):
    env.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: DAY)
    codes = [f"60000{i}" for i in range(1, 8)]
    path = tmp_path / "data" / "etf_account.json"
    adapters = build_production_adapters(
        path,
        clock=FixedClock(DAY),
        close_prices=_CloseFeed(dict.fromkeys(codes[:6], 20)),
    )
    ledger = PortfolioLedger.initialize(
        path,
        asof="2026-09-30",
        cash=25000,
        positions=[dict(code=c, count=1000, price=20, strategy="quality") for c in codes[:6]],
        budgets={"quality": 1.0},
        cash_allocations={"quality": 25000},
        adapters=adapters,
    )
    ledger.reconcile({"close"}, asof="2026-10-01")
    _patch_signal_data(env, universe=set(codes))
    _patch_execute_data(env, dict.fromkeys(codes, 20))

    account_advice.publish_quality(DAY.isoformat(), path=path)
    # V=145000 -> B(V)=20000；满6只且现金25000 >= 20000，直接开第7只（20000/20=1000股）。
    assert [(o["side"], o["code"], o["qty"]) for o in quality(path)["suggestions"]] == [("buy", "600007", 1000)]


def test_position_change_after_signal_commit_forces_reselection_on_retry(account, env):
    from src.quality_pool import signal

    original = signal.build_snapshot

    def changing_holdings(*args, **kwargs):
        event(account, "buy", code="600003", qty=100, price=10, fee=0)
        return original(*args, **kwargs)

    env.setattr(signal, "build_snapshot", changing_holdings)
    with pytest.raises(ValueError, match="账户已更新"):
        account_advice.publish_quality(DAY.isoformat(), path=account)
    state = read_ledger_raw(account)["quality_state"]
    assert state["signal_retry"] and state["pending_plan"] is None
    env.setattr(signal, "build_snapshot", original)
    account_advice.publish_quality(DAY.isoformat(), path=account)
    assert read_ledger_raw(account)["quality_state"]["exit_queue"] == {"600003": config.EXIT_OUT_OF_POOL}


def test_quality_cycle_runs_through_single_injected_feed_adapter(tmp_path, env):
    import pandas as pd

    path = tmp_path / "data" / "etf_account.json"
    adapters = build_production_adapters(path, clock=FixedClock(DAY), close_prices=_CloseFeed({"510300": 1}))
    ledger = PortfolioLedger.initialize(
        path,
        asof="2026-09-30",
        cash=21000,
        positions=[{"code": "510300", "count": 1000, "price": 1, "strategy": "core"}],
        budgets={"core": 0.5, "quality": 0.5},
        cash_allocations={"core": 9000, "quality": 12000},
        adapters=adapters,
    )
    ledger.reconcile({"close"}, asof="2026-10-01")

    class _FakeFeed:
        def fetch_universe(self, signal_date):
            return {"600001"}

        def fetch_signal_status(self, codes, asof, today):
            return pd.DataFrame(
                {"is_st": False, "is_suspended": False},
                index=pd.Index(codes, name="code"),
            )

        def fetch_execution_status(self, codes, exec_date):
            return pd.DataFrame(
                {"is_st": False, "is_suspended": False, "high_limit": 11.0, "low_limit": 9.0},
                index=pd.Index(codes, name="code"),
            )

        def fetch_closes(self, codes, asof, *, rows=config.SCORE_CLOSES):
            return pd.DataFrame({c: 10.0 for c in codes}, index=pd.bdate_range(end=asof, periods=rows))

        def raw_closes_at(self, codes, asof):
            return {c: 10.0 for c in codes}

        def fetch_fundamentals(self, codes, asof, raw_closes=None, *, min_profit_yoy=None):
            return pd.DataFrame.from_dict(
                {c: dict(roe_ttm_pct=16.0, roe_deduct_ttm_pct=16.0, adjusted_profit=120.0, adjusted_yoy_pct=20.0, pe_ttm=15.0, normalized_pe=14.0, pe_used=14.0, pb=2.0)
                 for c in codes},
                orient="index",
            )

        def fetch_industries(self, codes, asof):
            return {c: c for c in codes}

        def fetch_realtime_prices(self, codes):
            return {c: 10.0 for c in codes}

        def day_limits(self, codes, exec_date, *, status=None):
            return {c: (11.0, 9.0) for c in codes}

        def names_for(self, codes):
            return {c: f"样例{c}" for c in codes}

    outcome = account_advice.publish_quality_cycle(DAY.isoformat(), path=path, feed=_FakeFeed())
    assert outcome.has_actionable_orders is True
    assert "600001" in outcome.advice_text
    assert "### 质量池全表" in (outcome.screening_text or "")
    assert "### 质量池全表" not in outcome.notify_text

    rerun = account_advice.publish_quality_cycle(DAY.isoformat(), path=path, feed=_FakeFeed())
    assert rerun.screening_text == outcome.screening_text
    assert rerun.full_text == outcome.full_text
