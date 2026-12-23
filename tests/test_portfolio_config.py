from copy import deepcopy
from datetime import date
import json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import pytest

from src import portfolio_config as config
from src.portfolio_ledger import FixedClock, PortfolioLedger, RecordEvent, build_production_adapters


class _CloseFeed:
    def __init__(self, prices):
        self._prices = prices

    def close_prices(self, codes, asof):
        return self._prices


@pytest.fixture
def account(tmp_path):
    path = tmp_path / "etf_account.json"
    adapters = build_production_adapters(
        path,
        clock=FixedClock(date(2025, 1, 7)),
        close_prices=_CloseFeed({"512010": 2}),
    )
    ledger = PortfolioLedger.initialize(
        path,
        asof="2025-01-03",
        cash=1000,
        positions=[dict(code="512010", count=100, price=2, strategy="core")],
        targets={"512010": 0.5},
        budgets={"core": 0.8, "rotation": 0.1},
        cash_allocations={"core": 1000},
        adapters=adapters,
    )
    ledger.reconcile({"close"}, asof="2025-01-06")
    return path


def _valuation(path):
    adapters = build_production_adapters(path, clock=FixedClock(date(2025, 1, 7)))
    return PortfolioLedger(path, adapters=adapters).valuation().to_dict()


def test_fund_confirmation_rules_are_optional_and_validate_per_code(account):
    path = config.path_for(account)
    cfg = config.load(path)
    assert config.fund_confirm_lag(cfg, "096001") == 1
    for invalid in [None, [], {"123": 2}, {"００００５１": 1}, {"096001": True}, {"096001": 3}, {"096001": "2"}]:
        with pytest.raises(ValueError, match="基金确认周期"):
            config.validate({**cfg, "fund_confirm_lags": invalid})
    config.save_config(path, {**cfg, "fund_confirm_lags": {"096001": 2}}, config.revision(cfg))
    assert config.fund_confirm_lag(config.load(path), "096001") == 2
    assert config.fund_confirm_lag(config.load(path), "110020") == 1


def test_only_config_file_stores_current_weights_and_budget(account):
    raw=json.loads(account.read_text(encoding='utf-8'))
    assert 'targets' not in raw and 'budgets' not in raw
    c=config.load(config.path_for(account))
    assert c['budgets']=={'core':.8,'rotation':.1}
    assert c['core'][0]['code']=='512010' and c['core'][0]['weight']==.5


def test_product_classification_persists_without_changing_account_facts(account):
    ledger = PortfolioLedger(account)
    ledger.apply(
        RecordEvent(
            {
                "date": "2025-01-06",
                "side": "fund_buy",
                "strategy": "core",
                "code": "512010",
                "qty": 10,
                "amount": 10,
                "nav": 1,
                "nav_date": "2025-01-06",
            },
            request_id="classify-fund-entry",
            revision=ledger.snapshot().revision,
        )
    )
    before = _valuation(account)
    raw_ledger = account.read_bytes()
    current = config.data(account)
    config.classify_asset(account, {"revision": current["revision"], "kind": "fund", "code": "512010", "asset_class": "cash"})
    after = _valuation(account)
    assert after["fund_positions"]["512010"]["asset_class"] == "cash"
    assert after["positions"][0]["asset_class"] == "equity"
    assert after["asset_allocation"]["cash"] == before["cash"] + 10
    assert account.read_bytes() == raw_ledger
    for key in ("cash", "equity", "pnl", "history", "cash_by_strategy"):
        assert after[key] == before[key]
    saved = config.data(account)
    assert saved["config"]["asset_classes"] == {"fund:512010": "cash"}
    saved["config"]["budgets"]["core"] = .7
    config.update(account, {"revision": saved["revision"], "config": saved["config"]})
    assert _valuation(account)["fund_positions"]["512010"]["asset_class"] == "cash"
    with pytest.raises(ValueError, match="配置"):
        config.classify_asset(account, {"revision": current["revision"], "kind": "listed", "code": "512010", "asset_class": "bond"})
    assert _valuation(account)["positions"][0]["asset_class"] == "equity"


@pytest.mark.parametrize("fields", [{"kind": "stock"}, {"code": "51201"}, {"asset_class": "unknown"}, {"asset_class": None}])
def test_invalid_product_classification_keeps_config(account, fields):
    before = config.path_for(account).read_bytes()
    payload = {"revision": config.data(account)["revision"], "kind": "listed", "code": "512010", "asset_class": "equity", **fields}
    with pytest.raises(ValueError):
        config.classify_asset(account, payload)
    assert config.path_for(account).read_bytes() == before


def test_editing_targets_preserves_cash_shares_pnl_and_history(account):
    before=_valuation(account);raw=account.read_bytes()
    c=config.data(account)
    changed=deepcopy(c['config'])
    changed['core'][0]['weight']=.3
    changed['budgets']['core']=.7
    config.update(account,{'revision':c['revision'],'config':changed})
    after=_valuation(account)
    for key in ('cash','equity','positions','pnl','history','cash_by_strategy'):
        assert after[key]==before[key]
    assert account.read_bytes()==raw
    assert after['strategies'][0]['budget']==840
    assert after['strategies'][0]['target_weights']['512010']==.3
    assert after['strategies'][0]['target_weights']['CASH']==.7


@pytest.mark.parametrize(('asset_weight','cash_weight'), [(None, 1), (.85, .15), (1, 0)])
def test_long_term_cash_weight_is_generated_from_assets(account, asset_weight, cash_weight):
    current = config.data(account)
    draft = current['config']
    draft['core'] = [] if asset_weight is None else [{**draft['core'][0], 'weight': asset_weight}]
    config.update(account, {'revision': current['revision'], 'config': draft})
    rows = config.load(config.path_for(account))['core']
    assert rows[-1]['code'] == 'CASH' and rows[-1]['weight'] == pytest.approx(cash_weight)
    assert sum(row['weight'] for row in rows) == pytest.approx(1)


def test_balanced_legacy_weights_keep_their_revision(account):
    draft = config.data(account)['config']
    draft['core'][1]['weight'] += 1e-10
    assert config.revision(config.validate(draft)) == config.revision(draft)


@pytest.mark.parametrize('mutation',[
    lambda c:c['core'].append({**c['core'][0], 'code':'510300', 'weight':.6}),
    lambda c:c['core'][0].update(code='123'),
    lambda c:c['core'][0].update(code='CASH'),
    lambda c:c['core'][0].update(weight=float('nan')),
    lambda c:c['core'][0].update(tracked_index='bad'),
    lambda c:c['budgets'].update(rotation=.8),
])
def test_invalid_configs_do_not_replace_valid_one(account,mutation):
    current=config.data(account);before=config.path_for(account).read_bytes()
    draft=deepcopy(current['config']);mutation(draft)
    with pytest.raises(ValueError):config.update(account,{'revision':current['revision'],'config':draft})
    assert config.path_for(account).read_bytes()==before


def test_stale_page_and_concurrent_saves_do_not_lose_edits(account):
    current=config.data(account)
    def update(core_weight):
        c=deepcopy(current['config']);c['budgets']['core']=core_weight
        try:config.update(account,{'revision':current['revision'],'config':c});return True
        except ValueError:return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(update,[.6,.7]))==[False,True]


def test_manual_edit_is_validated_and_invalidates_old_page(account):
    current=config.data(account)
    changed=deepcopy(current['config']);changed['budgets']['core']=.6
    config.path_for(account).write_text(json.dumps(changed),encoding='utf-8')
    assert _valuation(account)['strategies'][0]['budget']==720
    with pytest.raises(ValueError,match='修改'):
        config.update(account,{'revision':current['revision'],'config':current['config']})
    changed['core'][0]['weight']=2
    config.path_for(account).write_text(json.dumps(changed),encoding='utf-8')
    with pytest.raises(ValueError):_valuation(account)


def test_history_can_restore_and_removed_asset_remains_held(account):
    current=config.data(account)
    changed=deepcopy(current['config'])
    changed['core']=[]
    config.update(account,{'revision':current['revision'],'config':changed})
    view=_valuation(account)['strategies'][0]
    assert view['positions'][0]['code']=='512010' and '512010' not in view['target_weights']
    history=config.data(account)
    old=next(h for h in history['history'] if h['revision']==current['revision'])
    config.update(account,{'revision':history['revision'],'config':old['config']})
    assert config.load(config.path_for(account))==current['config']


def test_metadata_changes_take_effect_without_restart(account):
    assert config.allocations(config.load(config.path_for(account)))[0].tracked_index=='000913'
    current=config.data(account);changed=deepcopy(current['config'])
    changed['core'][0]['tracked_index']='000922'
    config.update(account,{'revision':current['revision'],'config':changed})
    assert config.allocations(config.load(config.path_for(account)))[0].tracked_index=='000922'


def test_grouped_targets_include_fund_once_in_account(account):
    initial = _valuation(account)
    active = config.data(account)
    draft = active["config"]
    draft["core"][0].update(label="医药配置", etf_codes=["510300"], fund_codes=["512010"])
    config.update(account, {"revision": active["revision"], "config": draft})
    draft = config.load(config.path_for(account))
    bad = deepcopy(draft)
    bad["core"].insert(1, {**draft["core"][0], "code": "510300", "weight": 0})
    with pytest.raises(ValueError, match="只能归入一个"):
        config.validate(bad)

    ledger = PortfolioLedger(account, adapters=build_production_adapters(account, close_prices=_CloseFeed({"512010": 2, "510300": 2})))
    ledger.apply(
        RecordEvent(
            {"date": "2025-01-06", "side": "buy", "code": "510300", "qty": 100, "price": 2, "fee": 0, "strategy": "core"},
            request_id="alternative-etf",
            revision=_valuation(account)["revision"],
        )
    )
    ledger.reconcile({"close"}, asof="2025-01-06")
    broker = _valuation(account)
    purchase = {"code": "512010", "qty": 12.345, "nav": 2, "nav_date": "2025-01-06",
                "side": "fund_buy", "amount": 24.69, "date": "2025-01-06"}
    ledger.apply(RecordEvent(purchase, request_id="confirmed-fund-1", revision=broker["revision"]))
    combined = _valuation(account)
    assert combined["cash"] == broker["cash"] - 24.69
    assert combined["equity"] == initial["equity"]
    assert combined["positions"] == broker["positions"]
    assert combined["fund_positions"]["512010"]["qty"] == 12.345
    core = combined["strategies"][0]
    assert core["allocation_budget"] == 960
    group = next(row for row in core["allocation_groups"] if row["id"] == "512010")
    assert group["name"] == "医药配置"
    assert group["market_value"] == 424.69
    assert [(row["kind"], row["code"]) for row in group["products"]] == [
        ("listed", "512010"), ("listed", "510300"), ("fund", "512010")]
    assert not core["suggestions"]

def test_grouped_sell_order_round_trips_and_rejects_unknown_members(account):
    active = config.data(account)
    draft = deepcopy(active["config"])
    draft["core"][0].update(etf_codes=["510300"], fund_codes=["512010"],
                            sell_order=["fund:512010", "listed:510300"])
    config.update(account, {"revision": active["revision"], "config": draft})
    saved = config.load(config.path_for(account))["core"][0]
    assert saved["sell_order"] == ["fund:512010", "listed:510300"]
    assert config.member_sell_order(saved) == ["fund:512010", "listed:510300", "listed:512010"]
    for bad in (["listed:999999"], ["fund:510300"], ["listed:510300", "listed:510300"], ["510300"], "listed:510300"):
        current = config.data(account)
        broken = deepcopy(current["config"])
        broken["core"][0]["sell_order"] = bad
        with pytest.raises(ValueError, match="组内卖出顺序"):
            config.update(account, {"revision": current["revision"], "config": broken})


def test_fund_only_target_remains_in_config_after_position_is_removed(account):
    active = config.data(account)
    draft = active["config"]
    draft["core"][0].update(code="FUND:012345", label="场外配置", fund_codes=["012345"],
                            valuation_kind="none", tracked_index=None, dividend_style=False)
    config.update(account, {"revision": active["revision"], "config": draft})
    assert [row.code for row in config.allocations(draft)] == ["CASH"]
    view = _valuation(account)
    purchase = {"code": "012345", "qty": 100.5, "nav": 1.2, "nav_date": "2025-01-06",
                "side": "fund_buy", "amount": 120.6, "date": "2025-01-06"}
    ledger = PortfolioLedger(account)
    ledger.apply(RecordEvent(purchase, request_id="fund-only-buy", revision=view["revision"]))
    view = _valuation(account)
    assert view["strategies"][0]["allocation_groups"][0]["market_value"] == 120.6
    ledger.apply(RecordEvent({**purchase, "side": "fund_redeem"}, request_id="fund-only-redeem", revision=view["revision"]))
    group = _valuation(account)["strategies"][0]["allocation_groups"][0]
    assert group["id"] == "FUND:012345" and group["market_value"] == 0
    assert group["weight"] == .5


def test_rotation_pool_seeded_on_init_and_editable(account):
    from src.etf.rotation import pool_from_config
    current=config.data(account)
    seeded=pool_from_config(current['config'])
    assert len(seeded) == 16 and seeded[0][0] == '510300'
    assert seeded[-1][0] == '501018'
    draft=deepcopy(current['config'])
    draft['rotation']={'pool':[{'code':'510300','group':'国内权益'},{'code':'518880','group':'商品'}]}
    config.update(account,{'revision':current['revision'],'config':draft})
    loaded=config.load(config.path_for(account))
    assert [(code,group) for code,_,group in pool_from_config(loaded)]==[('510300','国内权益'),('518880','商品')]


def test_config_without_rotation_pool_is_valid_but_engine_refuses(account):
    from src.etf.rotation import pool_from_config
    current=config.data(account)
    draft=deepcopy(current['config']);draft.pop('rotation')
    config.update(account,{'revision':current['revision'],'config':draft})
    with pytest.raises(ValueError,match='rotation.pool'):
        pool_from_config(config.load(config.path_for(account)))


@pytest.mark.parametrize('mutation',[
    lambda c:c.update(rotation={'pool':[]}),
    lambda c:c.update(rotation={'pool':[{'code':'51030','group':'国内权益'}]}),
    lambda c:c.update(rotation={'pool':[{'code':'510300','group':'国内权益'}]*2}),
    lambda c:c.update(rotation={'pool':[{'code':'510300','group':''}]}),
    lambda c:c.update(rotation={'pool':[{'code':'510300'}]}),
    lambda c:c.update(rotation={'pools':[]}),
])
def test_invalid_rotation_pool_does_not_replace_valid_config(account,mutation):
    current=config.data(account);before=config.path_for(account).read_bytes()
    draft=deepcopy(current['config']);mutation(draft)
    with pytest.raises(ValueError):config.update(account,{'revision':current['revision'],'config':draft})
    assert config.path_for(account).read_bytes()==before


def test_legacy_migration_is_exact_and_never_overwrites_new_config(tmp_path):
    path=tmp_path/'etf_account.json'
    # 只测试配置从账本中分离，持仓使用当前流水格式。
    source = tmp_path / "source.json"
    PortfolioLedger.initialize(source, asof="2025-01-03", cash=1000,
                               positions=[dict(code="512010", count=100, price=2, strategy="core")])
    legacy = json.loads(source.read_bytes())
    legacy.update(targets={"512010": .123456789, "CASH": .876543211}, budgets={"core": .83, "rotation": .07})
    path.write_text(json.dumps(legacy), encoding="utf-8")
    c = config.migrate(path)
    assert c['core'][0]['weight']==.123456789
    assert 'targets' not in json.loads(path.read_text(encoding='utf-8'))
    ledger = PortfolioLedger(path, adapters=build_production_adapters(path, close_prices=_CloseFeed({"512010": 2})))
    ledger.reconcile({"close"}, asof="2025-01-06")
    before=_valuation(path)
    raw=path.read_bytes();config.migrate(path)
    assert path.read_bytes()==raw
    assert _valuation(path)['equity']==before['equity']==1200
