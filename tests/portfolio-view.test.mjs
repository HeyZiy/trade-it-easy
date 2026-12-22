import assert from 'node:assert/strict';
import test from 'node:test';
import { createPortfolioView } from '../dashboard/portfolio-view.js';

function allocationRow(weight, gap, outside = false) {
  const budget = 160000;
  const target = weight * budget;
  const group = {
    id: outside ? 'outside-fund:020884' : '020884', outside, weight,
    products: [{ kind: 'fund', code: '020884', qty: 434.98 }],
    market_value: target + gap, target_value: target, gap_amount: gap,
    absolute_deviation: Math.abs(gap) / budget,
    relative_deviation: weight ? Math.abs(gap) / target : null,
    absolute_review: false, relative_review: false, trade_eligible: false,
  };
  const view = createPortfolioView({
    currentAccount: () => ({}), ownerViews: () => [], fundDisplayName: () => '',
  });
  const page = view.fundedStrategyPage({
    id: 'core', kind: 'allocation', allocation_budget: budget,
    allocation_assets: budget, allocation_groups: [group],
  });
  return page.match(/<tr data-allocation-code=.*?<\/tr>/)[0];
}

test('目标外持仓的偏离小于一个百分点时仍显示超配金额', () => {
  const row = allocationRow(0, 634.85, true);
  assert.match(row, /目标外持仓/);
  assert.doesNotMatch(row, /已配平/);
  assert.match(row, /超配 634\.85 元/);
  assert.match(row, /偏离 0\.40 个百分点/);
});

test('零权重须无差额才配平，正权重保留一个百分点容差', () => {
  assert.match(allocationRow(0, 0.01), /超配 0\.01 元/);
  assert.match(allocationRow(0, 0), /已配平/);
  assert.match(allocationRow(0.1, 1600), /已配平/);
});
