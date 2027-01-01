import { esc, finite, sortTh, nextSort, sortRows } from './ui-core.js';

import { API } from './endpoints.js';

import { number, price, money, amount, signed, percent, ratio, isAllocation, acceptsFunds, HOLDING_NAMES, ASSET_NAMES, STRATEGY_LABELS, fundShares, quotePrice, valuationLabel, includedPending } from './dashboard-format.js';



import { chartSection } from './performance.js';

import { custodyName } from './trading-accounts.js';

const ALLOCATION_TOLERANCE = 0.01;
const allocationToleranceNote = `目标权重大于零的配置项在偏离不超过 ${ALLOCATION_TOLERANCE*100} 个百分点时视为配平。目标权重为零时，差额为零才视为配平`;
const isAllocationBalanced = deviation => Math.abs(deviation) <= ALLOCATION_TOLERANCE + Number.EPSILON;

const pendingNote = amount => amount > 0 ? `<small>${includedPending(amount)}</small>` : '';

export function createPortfolioView({
  currentAccount, ownerViews, strategyName, fundDisplayName,
  recordSection, recordsExpanded, receiptText, pendingFundSection,
}) {
  let holdingKind = '';
  const sorts = {holdings: {key: null, dir: 1}, area: {key: null, dir: 1}, core: {key: null, dir: 1}, rotation: {key: null, dir: 1}};

  function warnings(account) {
    const messages = [...(account?.error ? [account.error] : []), ...(account?.warnings || [])];
    const labels = {
      '投资账户尚未初始化':'尚未创建账本。',
      '最新成绩待重新估值，曲线保留最近有效数据。':'收盘收益待更新，暂显示最近有效记录。'
    };
    return [...new Set(messages.map(message=>labels[message] || message))].map(message => `<div class="warning">${esc(message)}</div>`).join('');
  }

  function summaryPage() {
    const account = currentAccount();
    return `${warnings(account)}${account.can_record ? accountDetails(account) : chartSection(account)}`;
  }

  function entryActions(view) {
    const expanded = recordsExpanded(view);
    const cashMenu = [
      view.id === 'etf' || view.holding_only ? '' : {action:'data-cash-rebalance', label:'现金再平衡', hint:'把各策略现金调到接近目标预算'},
      {action:'data-open-cash', label:'分配现金', hint:'把账户现金分派给各策略'},
      {action:'id:cash-transfer', label:currentAccount().trading_accounts?'策略间划转现金':'划转现金', hint:'策略之间挪现金，不动持仓'},
    ].filter(Boolean);
    const menu = items => `<div class="action-menu"><button type="button" class="text-button action-menu-toggle" aria-haspopup="true" aria-expanded="false">现金 ▾</button><div class="action-menu-list" hidden>${items.map(item =>
      `<button type="button" class="action-menu-item" ${item.action.startsWith('id:') ? `id="${item.action.slice(3)}"` : item.action}><span>${esc(item.label)}</span><small>${esc(item.hint)}</small></button>`).join('')}</div></div>`;
    return `<div class="account-entry-bar"><div class="allocation-actions">
      <button type="button" id="manual-entry" class="primary-button">＋ 记一笔</button>
      <button type="button" id="account-records-link" class="secondary-button" aria-controls="account-records" aria-expanded="${expanded}">${expanded ? '收起流水' : '查看流水'}</button>
      ${view.id === 'etf' ? '<button type="button" class="secondary-button" data-holding-filter="" aria-controls="account-holdings">查看持仓</button>' : ''}
      <button type="button" id="fund-orders-open" class="secondary-button" data-open-fund-order="">场外订单</button>
      ${view.id === 'etf' ? '<button type="button" id="dca-settings" class="text-button">定投计划</button>' : ''}
      ${cashMenu.length ? menu(cashMenu) : ''}
      <button type="button" id="position-transfer" class="text-button">持仓划转</button>
    </div><p id="entry-receipt" class="subtle" role="status">${esc(receiptText())}</p></div>`;
  }

  function assetComposition(account) {
    const assets = Object.entries(account.asset_allocation || {})
      .filter(([, amount]) => amount === null || amount > 0);
    const sized = account.equity > 0 && assets.every(([, amount]) => finite(amount));
    const pending = account.pending_fund_value || 0;
    const inTransit = account.receivables || 0;
    const bar = sized ? `<div class="asset-strip" aria-hidden="true">${assets.map(([kind, amount]) =>
      `<i class="asset-${kind}" style="flex-grow:${amount / account.equity}"></i>`).join('')}${pending + inTransit ? `<i class="asset-pending" style="flex-grow:${(pending + inTransit) / account.equity}"></i>` : ''}</div>` : '';
    const labels = assets.map(([kind, amount]) => {
      const value = finite(amount) ? `${money(amount)} 元` : '待估值';
      const detail = kind === 'cash' && finite(amount) ? `账面现金 ${money(account.cash)} 元 · 货币基金 ${money(amount - account.cash)} 元` : value;
      const label = `<i class="asset-${kind}"></i>${ASSET_NAMES[kind]} <b>${sized ? ratio(amount, account.equity) : value}</b>`;
      return `<button type="button" data-holding-filter="class:${kind}" aria-controls="account-holdings" title="${detail}">${label}</button>`;
    }).join('');
    return `<div class="asset-composition" role="group" aria-label="资产构成">${bar}<div class="asset-labels">${labels}
      ${pending ? `<span><i class="asset-pending"></i>申购在途 <b>${money(pending)} 元</b></span>` : ''}
      ${inTransit ? `<span><i class="asset-pending"></i>赎回在途 <b>${money(inTransit)} 元</b></span>` : ''}
    </div></div>`;
  }

  function accountSummary(account) {
    const latest = (account.history || []).findLast(row => finite(row.nav) && row.nav > 0);
    const pnl = finite(account.pnl) ? `${account.pnl > 0 ? '+' : ''}${money(account.pnl)}` : '待估值';
    const cash = ownerViews().map(({id, name}) =>
      `<div><dt>${esc(name)}</dt><dd>${money(account.cash_by_strategy[id])}</dd></div>`).join('');
    return `<section class="reconciliation" aria-label="账户摘要">
      <div class="reconciliation-top">
        <div class="hero-metric"><span>总资产 / 元</span><strong>${finite(account.equity) ? money(account.equity) : '待估值'}</strong><small>${esc(valuationLabel(account.valuation))}</small>${pendingNote(account.pending_fund_value)}</div>
        <div><span>累计盈亏 / 元</span><b class="${account.pnl > 0 ? 'is-gain' : account.pnl < 0 ? 'is-loss' : ''}">${pnl}</b></div>
        <div><span>累计收益率</span><b>${percent(latest?.nav)}</b>${latest ? `<small>收盘 · ${esc(latest.date)}</small>` : ''}</div>
        <div><span>账面现金 / 元</span><button type="button" id="account-cash-toggle" aria-label="查看各策略现金明细" aria-controls="account-cash-detail" aria-expanded="false"><b>${money(account.cash)}</b></button></div>
      </div>
      <dl id="account-cash-detail" class="reconciliation-cash" aria-label="各策略现金（元）" hidden>${cash}</dl>
      ${assetComposition(account)}
      <details class="calculation-note"><summary>盈亏对账</summary><p>累计净入金 ${money(account.net_contributed)} 元</p><p>累计盈亏等于总资产减累计净入金。收益率按有效收盘净值计算，扣除入出金影响。</p></details>
    </section>`;
  }

  function recordLink(code,channel) {
    return `<button type="button" class="text-button" data-record-code="${esc(code)}" data-record-channel="${channel}" aria-label="查看 ${esc(code)} 流水">流水</button>`;
  }

  function positionActions(code, strategy, held=true, suggestion=null) {
    const sides = held ? ['buy','sell'] : ['buy'];
    const rotation = strategy==='rotation';
    if (rotation && suggestion?.side==='sell') sides.reverse();
    const buttons = sides.map(side => {
      const matched = suggestion?.side===side;
      const label = (rotation && matched ? '记' : '') + (side==='buy' ? '买入' : '卖出');
      const attrs = matched ? `data-fill="${suggestion.index}"` : `data-position-side="${side}" data-code="${esc(code)}" data-strategy="${esc(strategy)}"`;
      return `<button type="button" class="text-button" ${attrs} aria-label="${label} ${esc(code)}">${label}</button>`;
    });
    return `<div class="position-actions">${buttons.join('')}${held ? recordLink(code,'listed') : ''}</div>`;
  }

  function fundActions(code, held, strategy='', accountId='') {
    if (strategy && !ownerViews().find(row => row.id === strategy)?.accepts_funds) return '';
    const accAttr = accountId ? ` data-account="${esc(accountId)}"` : '';
    const action = (side, label) => `<button type="button" class="text-button" data-fund-side="${side}" data-code="${esc(code)}" data-strategy="${esc(strategy)}"${accAttr}>${label}</button>`;
    const remind = held ? `<button type="button" class="text-button" data-fund-remind="${esc(code)}" data-strategy="${esc(strategy)}"${accAttr}>预约卖出</button>` : '';
    const dca = strategy ? `<button type="button" class="text-button" data-fund-dca="${esc(code)}" data-strategy="${esc(strategy)}">定投</button>` : '';
    const orders = `<button type="button" class="text-button" data-open-fund-order="" data-open-fund-order-code="${esc(code)}">订单</button>`;
    return `<div class="position-actions">${action('fund_buy','申购')}${held ? action('fund_redeem','赎回') : ''}${remind}${dca}${orders}${recordLink(code,'fund')}</div>`;
  }

  function fundHoldingHint(code, strategy='', accountId='') {
    const lots = (currentAccount().fund_lots?.lots || []).filter(item =>
      item.code === code && (!strategy || item.strategy === strategy) && (!accountId || item.trading_account === accountId));
    if (!lots.length) return '';
    const minDays = Math.min(...lots.map(item => item.held_days));
    const maxDays = Math.max(...lots.map(item => item.held_days));
    const all7d = lots.every(item => item.ready_7d);
    const max7dDate = lots.map(item => item.min_7d_sell_date).sort().at(-1);
    const span = minDays === maxDays ? `持有 ${minDays} 天` : `持有 ${minDays}~${maxDays} 天`;
    return `<small>${span}${all7d ? '' : ` · ${max7dDate} 全满7天`}</small>`;
  }

  function deferredSellReminder(products, strategyId) {
    const codes = new Set(products.filter(p => p.kind === 'fund').map(p => p.code));
    if (!codes.size) return null;
    return (currentAccount().sell_reminders || [])
      .find(item => item.strategy === strategyId && codes.has(item.code) && !item.due_next_trade_day) || null;
  }

  function fundMark(row) {
    return finite(row.nav) ? `${row.nav.toLocaleString('zh-CN',{maximumFractionDigits:8})}<small>净值日 ${esc(row.date)}</small>` : '<small class="price-pending">待估值</small>';
  }

  function holdingOwnership(code, owners, kind) {
    if (!owners.length) return '';
    const ownerRows = owners.map(({strategy, shares}) => {
      const transfer = `<button type="button" class="text-button" data-holding-transfer data-code="${esc(code)}" data-kind="${kind}" data-strategy="${esc(strategy)}" aria-label="从${esc(strategyName(strategy))}划转 ${esc(code)}">划转</button>`;
      return `<div class="holding-owner"><span>${esc(strategyName(strategy))}${owners.length > 1 ? ` · ${shares} 份` : ''}</span>${transfer}</div>`;
    }).join('');
    return owners.length === 1 ? ownerRows : `<details class="holding-owners"><summary>${owners.length} 个策略</summary>${ownerRows}</details>`;
  }

  function assetClassButton(row, kind) {
    return `<button type="button" class="text-button" data-classify-asset data-code="${esc(row.code)}" data-kind="${kind}" data-category="${row.asset_class || 'unknown'}" aria-label="设置 ${esc(row.code)} 的资产类别">${row.asset_class && row.asset_class !== 'unknown' ? ASSET_NAMES[row.asset_class] : '设置分类'}</button>`;
  }

  function accountIds(account) {
    const settings = account.trading_accounts;
    return [...new Set([
      ...(settings ? Object.keys(settings.accounts) : []),
      ...(account.custody_positions || []).map(row => row.account),
      ...Object.keys(account.custody_cash || {}),
      ...Object.values(account.fund_pending || {}).map(order => order.trading_account || 'unlocated'),
    ])];
  }

  // 行粒度为「标的 × 交易账户」：现金按账户单独成行（份额=金额、净值 1），持仓按账户切片拆行，
  // 在途申购归到对应账户切片上，账户间划转与策略间划转都挂在行内。
  function holdingsTable(account) {
    const settings = account.trading_accounts;
    const custody = account.custody_positions || [];
    const pendingBySlice = new Map();
    for (const order of Object.values(account.fund_pending || {})) {
      const key = `${order.code}|${order.trading_account || 'unlocated'}`;
      const entry = pendingBySlice.get(key) || {amount: 0, orders: []};
      entry.amount += order.amount;
      entry.orders.push(order);
      pendingBySlice.set(key, entry);
    }
    const share = value => finite(value) && account.equity > 0 ? value / account.equity : null;
    const fundCodes = new Set([...Object.keys(account.fund_positions || {}), ...[...pendingBySlice.keys()].map(key => key.split('|')[0])]);
    const products = [
      ...account.positions.map(row => ({kind: 'listed', code: row.code, name: row.name, qty: row.count, price: finite(row.close) ? row.close : null, asset_class: row.asset_class, source: row})),
      ...[...fundCodes].map(code => {
        const row = (account.fund_positions || {})[code] || {code, market_value: 0};
        return {kind: 'fund', code, name: fundDisplayName(code) || '场外基金', qty: finite(row.qty) ? row.qty : null, price: finite(row.nav) ? row.nav : null, asset_class: row.asset_class, source: row};
      }),
    ];
    const ids = accountIds(account);
    const fallbackId = ids[0] || 'unlocated';
    const groups = new Map();
    const groupOf = id => groups.get(id) || groups.set(id, []).get(id);
    for (const product of products) {
      const slicesById = new Map();
      for (const row of custody.filter(item => item.kind === product.kind && item.code === product.code)) {
        slicesById.set(row.account, [...(slicesById.get(row.account) || []), row]);
      }
      const pendingIds = [...pendingBySlice.keys()].filter(key => key.startsWith(`${product.code}|`)).map(key => key.slice(product.code.length + 1));
      const rowIds = [...new Set([...slicesById.keys(), ...pendingIds])];
      if (!rowIds.length) rowIds.push(fallbackId);
      for (const id of rowIds) {
        const slices = slicesById.get(id) || [];
        const entry = pendingBySlice.get(`${product.code}|${id}`);
        const pendingAmount = entry ? entry.amount : 0;
        const base = slices.length
          ? (slices.every(row => finite(row.market_value)) ? slices.reduce((sum, row) => sum + row.market_value, 0) : null)
          : (entry ? 0 : product.source.market_value);
        const value = finite(base) ? base + pendingAmount : null;
        const qty = slices.length ? slices.reduce((sum, row) => sum + (finite(row.qty) ? row.qty : 0), 0) : (entry ? null : product.qty);
        const owners = slices.length
          ? slices.map(row => ({strategy: row.strategy, shares: product.kind === 'fund' ? fundShares(row.qty) : number(row.qty)}))
          : product.kind === 'fund'
            ? Object.entries(account.strategy_fund_positions || {}).filter(([, positions]) => positions[product.code]?.qty > 0).map(([strategy, positions]) => ({strategy, shares: fundShares(positions[product.code].qty)}))
            : account.strategy_positions.filter(item => item.code === product.code && item.count > 0).map(item => ({strategy: item.strategy, shares: number(item.count)}));
        const strategy = owners.length === 1 ? owners[0].strategy : '';
        const ownership = holdingOwnership(product.code, owners, product.kind) + assetClassButton(product.source, product.kind);
        const moves = slices.map(row => `<button type="button" class="text-button" data-custody-account="${esc(id)}" data-custody-row="${custody.indexOf(row)}">划转</button>`).join('');
        const links = (entry ? entry.orders : []).map(order => `<button type="button" class="text-button" data-open-fund-order="${esc(order.id)}">订单</button>`).join('');
        const fund = product.kind === 'fund';
        const held = qty > 0;
        const actions = fund ? fundActions(product.code, held, strategy, id) : positionActions(product.code, strategy, held);
        const mark = fund ? (held ? fundMark(product.source) : '—') : quotePrice(product.source);
        const holdingHint = fund && held ? fundHoldingHint(product.code, '', id) : '';
        const shares = qty === null ? (entry ? '待确认' : '—') : (fund ? fundShares(qty) : number(qty));
        const mobileCount = ` · ${shares}${qty === null ? '' : ' 份'}`;
        groupOf(id).push({
          name: product.name, account: id, qty, price: product.price, amount: value, ratio: share(value),
          html: `<tr data-holding-kind="${product.kind}" data-asset-class="${product.asset_class || 'unknown'}" data-account="${esc(id)}" data-amount="${value === null ? '' : value}" data-ratio="${share(value) === null ? '' : share(value)}"><td>${esc(product.name)}<small>${esc(product.code)}<span class="holding-mobile-count">${mobileCount}</span></small>${holdingHint}${ownership}</td><td>${esc(custodyName(account, id))}</td><td class="num">${shares}</td><td class="num">${mark}</td><td class="num">${value === null ? '待估值' : money(value)}${pendingNote(pendingAmount)}</td><td class="num">${ratio(value, account.equity)}</td><td>${actions}${moves}${links}</td></tr>`,
        });
      }
    }
    const ordered = [];
    for (const id of ids) {
      const cash = (account.custody_cash || {})[id] || 0;
      const movable = settings && Object.keys(settings.accounts).some(other => other !== id);
      ordered.push({
        name: '现金', account: id, qty: cash, price: 1, amount: cash, ratio: share(cash),
        html: `<tr data-holding-kind="cash" data-asset-class="cash" data-account="${esc(id)}" data-amount="${cash}" data-ratio="${share(cash) === null ? '' : share(cash)}"><td>现金<small>账面余额</small></td><td>${esc(custodyName(account, id))}</td><td class="num">${money(cash)}</td><td class="num">1.00</td><td class="num">${money(cash)}</td><td class="num">${ratio(cash, account.equity)}</td><td><button type="button" class="text-button" data-cash-adjust="${esc(id)}">校准</button>${movable ? `<button type="button" class="text-button" data-custody-account="${esc(id)}" data-custody-row="-1">${id === 'unlocated' ? '分配' : '划转'}</button>` : ''}</td></tr>`,
      });
      ordered.push(...(groups.get(id) || []));
    }
    for (const [id, rows] of groups) if (!ids.includes(id)) ordered.push(...rows);
    const rows = sortRows(ordered, sorts.holdings, (row, key) => row[key]);
    return `<div class="table-wrap"><table class="account-holdings-table"><thead><tr>${sortTh('标的','name',sorts.holdings)}<th scope="col">交易账户</th>${sortTh('份额','qty',sorts.holdings,true)}${sortTh('价格 / 元','price',sorts.holdings,true)}${sortTh('当前金额 / 元','amount',sorts.holdings,true)}${sortTh('资产占比','ratio',sorts.holdings,true)}<th scope="col">操作</th></tr></thead><tbody>${rows.map(row=>row.html).join('')}<tr id="holdings-empty" hidden><td colspan="7" class="empty">暂无持仓</td></tr></tbody><tfoot><tr><th scope="row">合计</th><td></td><td></td><td></td><td class="num" data-holdings-total="amount"></td><td class="num" data-holdings-total="ratio"></td><td></td></tr></tfoot></table></div>`;
  }

  function accountDetails(account) {
    const assetFilters = Object.keys(account.asset_allocation || {}).map(kind => `<option value="class:${kind}">${ASSET_NAMES[kind]}</option>`).join('');
    const kinds = new Set(Object.keys(account.holdings_by_kind));
    if (Object.keys(account.fund_positions || {}).length || Object.keys(account.fund_pending || {}).length) kinds.add('fund');
    const filters = [...kinds].map(kind => `<option value="${kind}">${HOLDING_NAMES[kind]}</option>`).join('');
    const accountFilters = accountIds(account).map(id => `<option value="account:${esc(id)}">${esc(custodyName(account, id))}</option>`).join('');
    return `${accountSummary(account)}${entryActions(account)}
      ${strategyAllocation(account)}${chartSection(account)}${pendingFundSection(account)}
      <section id="account-holdings" class="section" aria-labelledby="account-holdings-title" tabindex="-1"><div class="section-heading"><h2 id="account-holdings-title">账户持仓</h2><select id="holding-filter" aria-label="持仓类别"><option value="">全部持仓</option><optgroup label="资产类别">${assetFilters}</optgroup><optgroup label="产品类型">${filters}</optgroup><optgroup label="交易账户">${accountFilters}</optgroup></select></div>
        ${holdingsTable(account)}</section>
      ${recordSection(account)}`;
  }

  function areaTable(area) {
    const pendingByFund = new Map();
    for (const order of Object.values(area.fund_pending || {})) {
      pendingByFund.set(order.code, (pendingByFund.get(order.code) || 0) + order.amount);
    }
    const fundPositions = area.fund_positions || {};
    const fundCodes = new Set([...Object.keys(fundPositions), ...pendingByFund.keys()]);
    const products = [...area.positions.map(row=>({...row,kind:'listed',pending:0})),
      ...[...fundCodes].map(code=>{
        const row=fundPositions[code] || {code, market_value:0};
        return {...row, kind:'fund', pending: pendingByFund.get(code) || 0};
      })];
    const rows = sortRows(products.map(row=>{
      const fund=row.kind==='fund';
      const name=fund ? fundDisplayName(row.code) : row.name;
      const held=fund ? !!row.qty : row.count > 0;
      const value=finite(row.market_value) ? row.market_value + row.pending : null;
      return {
        name: name || row.code, qty: fund ? (finite(row.qty) ? row.qty : null) : row.count, amount: value,
        html: `<tr><td>${esc(name || row.code)}<small>${esc(row.code)}</small></td><td class="num">${fund ? fundShares(row.qty) : number(row.count)}</td><td class="num">${value === null ? '待估值' : money(value)}${pendingNote(row.pending)}</td><td>${fund ? fundActions(row.code,held,area.id) : positionActions(row.code,area.id)}${held ? holdingOwnership(row.code,[{strategy:area.id,shares:fund ? fundShares(row.qty) : number(row.count)}],row.kind) : ''}</td></tr>`,
      };
    }), sorts.area, (row,key)=>row[key]);
    return rows.length ? `<div class="table-wrap"><table class="area-holdings-table"><thead><tr>${sortTh('标的','name',sorts.area)}${sortTh('份额','qty',sorts.area,true)}${sortTh('当前金额 / 元','amount',sorts.area,true)}<th scope="col">操作</th></tr></thead><tbody>${rows.map(row=>row.html).join('')}</tbody></table></div>` : '<p class="empty">暂无待定持仓</p>';
  }

  function holdingAreaPage(area) {
    return `<div class="stats">${[['资产',area.assets,area.pending_fund_value],['持仓与在途',area.invested,area.pending_fund_value],['现金',area.cash],['累计盈亏',area.pnl]].map(([label,value,pending])=>`<div class="stat"><span>${label} / 元</span><b>${money(value)}</b>${pendingNote(pending)}</div>`).join('')}</div>
      ${entryActions(area)}<section class="section"><div class="section-heading"><h2>待定持仓</h2></div>
      ${areaTable(area)}</section>
      ${pendingFundSection(area,[])}${recordSection(area)}`;
  }

  function fundedStrategyPage(strategy) {
    if (strategy.holding_only) return holdingAreaPage(strategy);
    const stats = [[finite(strategy.budget) ? money(strategy.budget) : finite(strategy.budget_pct)?'待估值':'待设置','目标资产 / 元'],[money(strategy.invested),strategy.pending_fund_value ? '持仓与在途 / 元' : '持仓市值 / 元',strategy.pending_fund_value],[`${strategy.pnl>0?'+':''}${money(strategy.pnl)}`,'累计盈亏 / 元'],[money(strategy.cash),'策略现金 / 元']];

    const canRecord = currentAccount().can_record;
    const status = strategy.status && strategy.status!=='已分配' ? `<p class="subtle">${esc(strategy.status)}</p>` : '';
    const allocation = isAllocation(strategy);
    const fundBuy = acceptsFunds(strategy) ? `<button type="button" data-fund-side="fund_buy" data-code="" data-strategy="${esc(strategy.id)}" class="text-button">场外申购</button>` : '';
    const settings = allocation ? `<a href="/settings/${esc(strategy.id)}" class="text-button">编辑组合配比</a>`
      : strategy.id==='rotation' ? '<a href="/settings/rotation" class="text-button">编辑标的池</a>' : '';
    const actions = canRecord && (fundBuy || settings) ? `<div class="core-actions">${fundBuy}${settings}</div>` : '';
    const strategyControls = Object.hasOwn(STRATEGY_LABELS, strategy.id)
      ? `<div class="strategy-controls" data-strategy-controls="${esc(strategy.id)}" data-can-publish="${!!canRecord}"></div>` : '';
    const pending = acceptsFunds(strategy) ? pendingFundSection(strategy, currentAccount().dca?.recorded_today_by_strategy?.[strategy.id]) : '';
    return `<div class="stats">${stats.map(([value,label,pending])=>`<div class="stat"><span>${label}</span><b>${esc(value)}</b>${pendingNote(pending)}</div>`).join('')}</div>
      ${canRecord ? entryActions(strategy) : ''}
      <section class="section"><div class="section-heading"><h2>${allocation ? '持仓与目标配比' : '持仓与调仓建议'}</h2>${actions}</div>${status}${strategyControls}${strategyPositionTable(strategy)}</section>
      ${pending}${chartSection(strategy)}${canRecord ? recordSection(strategy) : ''}`;
  }

  function rotationBrief(strategy) {
    const suggestions = strategy.suggestions || [];
    const date = strategy.signal_date ? `信号日期 ${esc(strategy.signal_date)}` : '';
    const status = strategy.advice_status || (suggestions.length ? '' : '等待交易日更新');
    const lines = suggestions.map((item,index) => {
      const sell = item.side==='sell';
      const code = item.name && item.name!==item.code ? `<small>${esc(item.code)}</small>` : '';
      return `<button type="button" aria-controls="rotation-order-${index}">
        <span class="signal-label ${sell ? 'sell' : 'buy'}">${sell ? '减持' : '增持'}</span>
        <span>${esc(item.name || item.code)}${code}</span><b>约 ${number(item.qty)} 份</b>
        <span aria-hidden="true">↓</span></button>`;
    });
    return `<div class="brief-heading"><h2>${suggestions.length} 条待核对</h2><span>${date}</span></div>
      ${lines.join('')}
      ${status ? `<p>${esc(status)}</p>` : ''}`;
  }

  function rotationPositionTable(strategy) {
    const suggestions = strategy.suggestions || [];
    const crossSection = strategy.cross_section || [];
    const metricsByCode = new Map(crossSection.map(row => [row.code, row]));
    const fmtScore = v => finite(v) ? `${v >= 0 ? '+' : ''}${v.toFixed(4)}` : '—';
    const fmtR2 = v => finite(v) ? v.toFixed(2) : '—';
    const fmtRet5 = v => finite(v) ? `${v >= 0 ? '+' : ''}${(v * 100).toFixed(1)}%` : '—';
    const crossSectionPanel = crossSection.length ? `<details class="rotation-cross-section"${strategy.positions.length || suggestions.length ? '' : ' open'}><summary>当日全池截面（${crossSection.length} 只）</summary><div class="table-wrap"><table class="allocation-table rotation-cross-table"><thead><tr><th>标的</th><th>类别</th><th class="num">20日斜率</th><th class="num">R²</th><th class="num">近5日</th><th>状态与提示</th></tr></thead><tbody>${crossSection.map(row => {
      const warnings = row.warnings || [];
      const r2Warn = warnings.some(w => w.includes('R²'));
      const ret5Warn = warnings.includes('近端转弱');
      const base = row.eligible ? (row.rank > 0 && row.rank <= 2 ? `第${row.rank}名` : `合格(${row.rank})`) : (finite(row.score) ? '不合格' : '数据不足');
      const warn = warnings.length ? ` · <span class="risk-note">${esc(warnings.join('、'))}</span>` : '';
      return `<tr><td>${esc(row.name)}<small>${esc(row.code)}</small></td><td>${esc(row.group || '')}</td><td class="num">${fmtScore(row.score)}</td><td class="num${r2Warn ? ' is-warn' : ''}">${fmtR2(row.r2)}</td><td class="num${ret5Warn ? ' is-warn' : ''}">${fmtRet5(row.ret5)}</td><td>${base}${warn}</td></tr>`;
    }).join('')}</tbody></table></div></details>` : '';

    const codes = [...new Set([...strategy.positions.map(row=>row.code),...suggestions.map(row=>row.code)])];
    const status = `<p class="subtle${strategy.id==='rotation' ? ' rotation-status' : ''}">${esc(strategy.advice_status || '等待交易日更新')}${strategy.signal_date ? ` · 信号日期 ${esc(strategy.signal_date)}` : ''}</p>`;
    if (!codes.length) return `${status}<div class="empty">暂无持仓与调仓信号</div>${crossSectionPanel}`;
    const rows = sortRows(codes.map(code=>{
      const position = strategy.positions.find(row=>row.code===code);
      const index = suggestions.findIndex(row=>row.code===code);
      const item = suggestions[index];
      const rotation = strategy.id==='rotation';
      const anchor = rotation && item ? ` id="rotation-order-${index}" tabindex="-1"` : '';
      const metric = metricsByCode.get(code);
      const warnings = metric?.warnings || [];
      const r2Warn = warnings.some(w => w.includes('R²'));
      const ret5Warn = warnings.includes('近端转弱');
      const riskHtml = warnings.length ? `<small class="risk-note">${esc(warnings.join(' · '))}</small>` : '';
      const rankHint = metric ? (metric.eligible ? (metric.rank > 0 && metric.rank <= 2 ? `当前第 ${metric.rank} 名` : `合格第 ${metric.rank} 名`) : (finite(metric.score) ? '趋势不合格' : '')) : '';
      const signal = item
        ? `<strong class="signal-label ${item.side}">${item.side==='sell' ? '减持' : '增持'}约 ${number(item.qty)} 份</strong><small>${money(item.amount)} 元 · ${esc(item.reason)}</small>${item.cash_note ? `<small class="cash-note">${esc(item.cash_note)}</small>` : ''}${riskHtml}`
        : (rankHint || riskHtml ? `${rankHint ? `<small class="subtle">${esc(rankHint)}</small>` : ''}${riskHtml}` : '<span class="subtle">—</span>');
      const quote = rotation && finite(item?.price) ? item.price : (position?.close ?? item?.price);
      const reference = rotation && finite(quote) ? `<br>参考价 ${price(quote)} 元` : '';
      const mobileHolding = position
        ? `持有 ${number(position.count)} 份 · ${amount(position.market_value)}${finite(position.market_value) ? ' 元' : ''}`
        : '未持仓';
      const mobileMetrics = metric ? `<br>斜率 ${fmtScore(metric.score)} · R² ${fmtR2(metric.r2)} · 近5日 ${fmtRet5(metric.ret5)}` : '';
      return {
        name: position?.name || item?.name || code,
        qty: finite(position?.count) ? position.count : null,
        price: quote,
        amount: finite(position?.market_value) ? position.market_value : null,
        score: finite(metric?.score) ? metric.score : null,
        r2: finite(metric?.r2) ? metric.r2 : null,
        ret5: finite(metric?.ret5) ? metric.ret5 : null,
        html: `<tr${anchor}${item ? ' class="allocation-attention"' : ''}><td>${esc(position?.name || item?.name || code)}<small>${esc(code)}</small><span class="allocation-mobile-values">${mobileHolding}${reference}${mobileMetrics}</span></td><td class="num">${number(position?.count || 0)}</td><td class="num">${quotePrice({close:quote})}</td><td class="num">${position ? amount(position.market_value) : '—'}</td><td class="num">${fmtScore(metric?.score)}</td><td class="num${r2Warn ? ' is-warn' : ''}">${fmtR2(metric?.r2)}</td><td class="num${ret5Warn ? ' is-warn' : ''}">${fmtRet5(metric?.ret5)}</td><td>${signal}</td><td>${positionActions(code,strategy.id,(position?.count || 0)>0,item ? {...item,index} : null)}${item ? `<button type="button" class="text-button signal-dismiss" data-dismiss="${index}">本轮忽略</button>` : ''}</td></tr>`,
      };
    }), sorts.rotation, (row,key)=>row[key]);
    return `${status}<div class="table-wrap"><table class="allocation-table rotation-allocation-table${strategy.id==='rotation' ? ' rotation-orders' : ''}"><thead><tr>${sortTh('标的','name',sorts.rotation)}${sortTh('持有份额','qty',sorts.rotation,true)}${sortTh('参考价 / 元','price',sorts.rotation,true)}${sortTh('持仓市值 / 元','amount',sorts.rotation,true)}${sortTh('20日斜率','score',sorts.rotation,true)}${sortTh('R²','r2',sorts.rotation,true)}${sortTh('近5日','ret5',sorts.rotation,true)}<th scope="col">本轮信号 / 提示</th><th scope="col">操作</th></tr></thead><tbody>${rows.map(row=>row.html).join('')}</tbody></table></div>${crossSectionPanel}`;
  }

  function statusBar(account) {
    if (!account?.can_record) return '';
    const value = amount => finite(amount) ? money(amount) : '待估值';
    const latest = (account.history || []).filter(row => finite(row.nav) && row.nav > 0).at(-1);
    const gain = latest ? `${signed((latest.nav - 1) * 100)}%` : '—';
    const pnl = finite(account.pnl) ? `${account.pnl > 0 ? '+' : ''}${value(account.pnl)}` : '—';
    return `<div class="status-bar-item"><span>总资产</span><div><b>${value(account.equity)}</b>${pendingNote(account.pending_fund_value)}</div></div>
      <div class="status-bar-item"><span>累计盈亏</span><b class="${account.pnl > 0 ? 'is-gain' : account.pnl < 0 ? 'is-loss' : ''}">${pnl}</b></div>
      <div class="status-bar-item"><span>累计收益率</span><b>${gain}</b></div>
      <div class="status-bar-item"><span>现金</span><b>${value(account.cash)}</b></div>`;
  }

  function bindReconciliation(account) {
    const filter = document.querySelector('#holding-filter');
    const rows = [...document.querySelectorAll('[data-holding-kind]')];
    function showHoldings(kind) {
      const assetClass = kind.startsWith('class:') ? kind.slice(6) : '';
      const accountId = kind.startsWith('account:') ? kind.slice(8) : '';
      const known = accountId ? rows.some(row => row.dataset.account === accountId)
        : Object.hasOwn(account.holdings_by_kind, kind) || Object.hasOwn(account.asset_allocation || {}, assetClass);
      holdingKind = known ? kind : '';
      filter.value = holdingKind;
      for (const row of rows) row.hidden = !!holdingKind && (accountId ? row.dataset.account !== accountId : assetClass ? row.dataset.assetClass !== assetClass : row.dataset.holdingKind !== holdingKind);
      document.querySelector('#holdings-empty').hidden = rows.some(row => !row.hidden);
      const visible = rows.filter(row => !row.hidden);
      const complete = visible.every(row => row.dataset.amount !== '');
      const total = visible.reduce((sum, row) => sum + Number(row.dataset.amount || 0), 0);
      document.querySelector('[data-holdings-total="amount"]').textContent = complete ? money(total) : '待估值';
      document.querySelector('[data-holdings-total="ratio"]').textContent = complete ? ratio(total, account.equity) : '—';
    }
    function jumpTo(id) {
      const section = document.getElementById(id);
      section.focus({preventScroll:true});
      section.scrollIntoView();
    }
    showHoldings(holdingKind);
    filter.onchange = () => showHoldings(filter.value);
    for (const button of document.querySelectorAll('[data-holding-filter]')) {
      button.onclick = () => { showHoldings(button.dataset.holdingFilter); jumpTo('account-holdings'); };
    }
    const cash = document.querySelector('#account-cash-detail');
    document.querySelector('#account-cash-toggle').onclick = event => {
      cash.hidden = !cash.hidden;
      event.currentTarget.setAttribute('aria-expanded', String(!cash.hidden));
    };
  }

  function strategyAllocation(account) {
    const rows = ownerViews().map(row => ({...row, target:row.holding_only ? row.residual_pct : row.budget_pct}));
    const bar = row => {
      const actual = finite(row.actual_pct) ? row.actual_pct * 100 : null;
      const target = finite(row.target) ? row.target * 100 : null;
      const gap = row.deviation;
      const deviation = !finite(gap) ? '' : gap === 0 ? '已配平' : `${gap > 0 ? '超配' : '低配'} ${money(Math.abs(gap))} 元`;
      const emphasized = actual !== null && target !== null && !isAllocationBalanced(row.actual_pct - row.target);
      const name = `<button type="button" class="allocation-strategy-link" data-strategy-tab="${esc(row.id)}">${esc(row.name)}</button>`;
      const pending = account.strategy_pending_fund_value?.[row.id] || 0;
      const positions = finite(row.invested) ? `${money(row.invested - pending)} 元` : '待估值';
      const direction = !finite(gap) || gap === 0 ? '' : gap > 0 ? 'over' : 'under';
      return `<div class="allocation-row">
        <div class="allocation-row-top">${name}<b>${finite(row.assets) ? `${money(row.assets)} 元` : '待估值'}</b></div>
        <div class="allocation-row-labels"><span>实际 ${actual === null ? (finite(account.equity) ? '—' : '待估值') : `${actual.toFixed(1)}%`}</span><span>${target === null ? '目标未设置' : `${row.holding_only ? '预算余量' : '目标'} ${target.toFixed(1)}%`}</span></div>
        <div class="allocation-track" aria-hidden="true">${actual === null ? '' : `<div class="allocation-fill allocation-${esc(row.id)}" style="width:${Math.max(0, Math.min(100, actual))}%"></div>`}${target === null ? '' : `<i class="allocation-target" style="left:${target}%"></i>`}</div>
        <div class="allocation-row-foot"><span>持仓 ${positions} · 现金 ${money(row.cash)} 元${pending ? ` · ${includedPending(pending)}` : ''}${row.receivables ? ` · 赎回在途 ${money(row.receivables)} 元` : ''}</span><strong class="${emphasized ? `allocation-gap is-${direction}` : gap === 0 ? 'allocation-balanced' : ''}">${deviation}</strong></div>
      </div>`;
    };
    const layer = (title, groupRows, tone) => `<div class="allocation-layer allocation-layer-${tone}"><div class="allocation-layer-head"><i class="layer-dot" aria-hidden="true"></i><h3>${title}</h3></div>${groupRows.map(bar).join('')}</div>`;
    const allocation = rows.filter(row => isAllocation(row));
    const satellites = rows.filter(row => !row.holding_only && !isAllocation(row));
    const bars = [layer('配置层', allocation, 'core'),
      satellites.length ? layer('量化卫星', satellites, 'satellite') : '',
      rows.filter(row=>row.holding_only).map(bar).join('')].join('');
    return `<section class="section strategy-panel" aria-labelledby="strategy-allocation-title">
      <div class="section-heading"><h2 id="strategy-allocation-title">策略配比</h2>
        <div class="allocation-actions"><button type="button" data-cash-rebalance class="text-button">现金再平衡</button>${account.can_record ? '<a href="/settings/budgets" class="text-button">编辑目标占比</a>' : ''}<a class="text-button" href="${API.etf.export}">导出配置与持仓</a><a class="text-button" href="https://github.com/HeyZiy/trade-it-easy/blob/main/docs/ALLOCATION.md" rel="noopener" target="_blank">口径说明 ↗</a></div>
      </div><div class="strategy-allocation-rows">${bars}</div></section>`;
  }

  function allocationProductRow(row, strategyId) {
    const fund = row.kind === 'fund';
    const held = fund ? !!row.qty : row.count > 0;
    const name = fund ? fundDisplayName(row.code) || '场外基金' : row.name;
    const shares = fund ? fundShares(row.qty) : number(row.count);
    const nav = row.nav?.toLocaleString('zh-CN', {maximumFractionDigits:8});
    const pending = row.pending_amount || 0;
    const note = [row.code, fund && !held && !pending && '暂无确认持仓'].filter(Boolean).join(' · ');
    const mark = fund ? (held ? fundMark(row) : '—') : quotePrice(row);
    const value = finite(row.market_value) ? row.market_value + pending : null;
    const cell = value === null ? '待估值' : money(value);
    const action = fund
      ? fundActions(row.code, held, strategyId)
      : positionActions(row.code, strategyId, held);
    const mobile = held ? `<small class="allocation-product-mobile">${shares} 份${fund ? (nav ? ` · 净值 ${nav}<br>${esc(row.date)}` : ' · 待估值') : ''}</small>` : '';
      const holdingHint = fund && held ? fundHoldingHint(row.code, strategyId) : '';
      return `<tr class="allocation-product-row">
      <td>${esc(name)}${note ? `<small>${esc(note)}</small>` : ''}${holdingHint}${mobile}</td>
      <td class="num">${shares}</td><td class="num">${fund || held ? mark : '—'}</td><td class="num">${cell}${pendingNote(pending)}</td>
      <td></td><td><span class="allocation-product-mobile">${held ? `${cell}${value === null ? '' : ' 元'}` : '—'}</span></td><td>${action}</td>
    </tr>`;
  }

  function groupProduct(group) {
    return group.products.length === 1 ? group.products[0] : null;
  }

  function groupQty(group) {
    const product = groupProduct(group);
    if (!product) return null;
    const value = product.kind === 'fund' ? product.qty : product.count;
    return finite(value) ? value : null;
  }

  function groupPrice(group) {
    const product = groupProduct(group);
    if (!product) return null;
    const value = product.kind === 'fund' ? product.nav : product.close;
    return finite(value) ? value : null;
  }

  function sortAllocationGroups(groups, sort) {
    const cash = groups.filter(group => group.id === 'CASH');
    const rest = groups.filter(group => group.id !== 'CASH');
    return [...sortRows(rest, sort, (group, key) => key === 'name' ? (fundDisplayName(group.name_fund_code) || group.name || '')
      : key === 'qty' ? groupQty(group)
      : key === 'price' ? groupPrice(group)
      : group[key]), ...cash];
  }

  const TABLES = {
    '.account-holdings-table': ['holdings', () => holdingsTable(currentAccount())],
    '.area-holdings-table': ['area', view => areaTable(view)],
    '.core-allocation-table': ['core', view => strategyPositionTable(view)],
    '.rotation-allocation-table': ['rotation', view => rotationPositionTable(view)],
  };

  // 排序统一走表头按钮；重排后整表重绘并重新绑定行内操作。
  function bindSort(view, bindAccountActions) {
    for (const [selector, [state, render]] of Object.entries(TABLES)) {
      const table = document.querySelector(selector);
      if (!table) continue;
      table.onclick = event => {
        const button = event.target.closest('[data-sort-key]');
        if (!button) return;
        const key = button.dataset.sortKey;
        sorts[state] = nextSort(sorts[state], key, button.closest('th').classList.contains('num'));
        const tmp = document.createElement('div');
        tmp.innerHTML = render(view);
        table.closest('.table-wrap').replaceWith(tmp.querySelector('.table-wrap'));
        bindAccountActions(view);
        bindSort(view, bindAccountActions);
        document.querySelector(`${selector} [data-sort-key="${key}"]`)?.focus();
      };
    }
  }

  function strategyPositionTable(strategy) {
    if (!isAllocation(strategy)) return rotationPositionTable(strategy);
    if (!strategy.allocation_groups.length) return '<div class="empty">请在「编辑组合配比」中添加配置项。</div>';
    const budget = strategy.allocation_budget;
    const assets = strategy.allocation_assets;
    const pct=value=>finite(value)?`${(value*100).toFixed(2)}%`:'—';
    const thresholds = strategy.rebalance_thresholds;
    const suggestions = strategy.suggestions || [];
    const thresholdNote = thresholds ? `偏离达到 ${(thresholds.single*100).toFixed(0)} 个百分点或该项目标权重的 ${(thresholds.relative*100).toFixed(0)}% 时重点高亮。达到任一阈值且缺口≥${thresholds.trade_amount.toFixed(0)} 元、可换算整手时，提供参考份额。目标外持仓单独判断，可卖市值达到 ${thresholds.trade_amount.toFixed(0)} 元就提醒清仓。已预约卖出的基金按预约日期提醒。` : '偏离提醒阈值暂不可用。';
    let basisNote = '请先在账户设置中填写策略目标占比。';
    if (budget > 0) {
      basisNote = '目标金额 = 配置目标资产 × 配置项权重。配比偏离按配置目标资产计算。';
    } else if (finite(strategy.budget_pct)) {
      basisNote = '账户估值待补齐后计算目标金额。';
    }
    const rows=sortAllocationGroups(strategy.allocation_groups, sorts.core).map(group=>{
      const {id:code, market_value:actual, weight, products,
        target_value:target, gap_amount:gap, absolute_deviation:deviation,
        relative_deviation:relative, absolute_review:absReview, relative_review:relReview,
        trade_eligible:tradeEligible} = group;
      const name = fundDisplayName(group.name_fund_code) || group.name;
      const pending = products.reduce((total, product) => total + (product.pending_amount || 0), 0);
      const position = products.length === 1 ? products[0] : null;
      const fund = position?.kind === 'fund';
      const held = fund ? position.qty > 0 : position?.count > 0;
      const shares = fund ? fundShares(position.qty) : number(position?.count);
      const mark = held ? (fund ? fundMark(position) : quotePrice(position)) : '—';
      const review = absReview || relReview;
      const deferred = gap > 0 && tradeEligible ? deferredSellReminder(products, strategy.id) : null;
      const level = deferred ? '' : review ? 'strong' : tradeEligible ? 'attention' : '';
      const index = suggestions.findIndex(item=>item.code===code);
      const item = suggestions[index];
      let difference;
      if (!finite(gap)) {
        const status = finite(strategy.budget_pct) ? '待估值' : '待设置目标';
        difference = `<span class="subtle">${status}</span>`;
      } else if (!review && (weight === 0 ? gap === 0 : isAllocationBalanced(deviation))) {
        difference = '<span class="subtle">已配平</span>';
      } else {
        const deviationText = finite(relative) ? `相对偏离 ${pct(relative)}` : `偏离 ${(deviation*100).toFixed(2)} 个百分点`;
        difference = `<strong class="allocation-gap">${gap>0 ? '超配' : '低配'} ${money(Math.abs(gap))} 元</strong><small>${deviationText}</small>${deferred ? `<small>已预约 ${esc(deferred.remind_date)} 卖出</small>` : ''}`;
      }
      const reference = item
        ? `<small>参考${item.side==='sell' ? '减持' : '增持'}约 ${number(item.qty)} 份</small>${item.cash_note ? `<small class="cash-note">${esc(item.cash_note)}</small>` : ''}`
        : tradeEligible && group.reference_price_missing ? '<small class="price-pending">参考份额待估值</small>' : '';
      let actions = '', details = '', productRows = '';
      if (code === 'CASH') {
        actions = '<button type="button" class="text-button" data-open-cash>分配现金</button>';
      } else if (position) {
        actions = fund ? fundActions(position.code, held, strategy.id)
          : positionActions(position.code, strategy.id, held, item ? {...item,index} : null);
        const productName = fund ? fundDisplayName(position.code) : position.name;
        const notes = [productName !== name && productName, position.code].filter(Boolean);
        details = `<small>${esc(notes.join(' · '))}</small>${fund && held ? fundHoldingHint(position.code, strategy.id) : ''}`;
        if (held) details += `<div class="allocation-product-mobile"><small>${shares} 份${fund ? ` · ${mark}` : ''}</small></div>`;
      } else {
        details = '<small>组内合计</small>';
        productRows = products.map(product => allocationProductRow(product, strategy.id)).join('');
      }
      const actualCell = amount(actual);
      const targetCell = finite(target) ? money(target) : (finite(strategy.budget_pct) ? '待估值' : '—');
      return `<tr data-allocation-code="${esc(code)}"${level ? ` class="allocation-${level}"` : ''}><td>${esc(name)}${group.outside ? '<small>目标外持仓</small>' : ''}${details}</td><td class="num">${shares}</td><td class="num">${mark}</td><td class="num">${actualCell}${pendingNote(pending)}<small>配置内 ${pct(assets>0 && finite(actual)?actual/assets:null)}</small></td><td class="num">${targetCell}<small>目标权重 ${pct(weight)}</small></td><td class="num">${difference}<span class="allocation-mobile-values">现 ${actualCell}${pending ? `<br>${includedPending(pending)}` : ''}<br>目标 ${targetCell}</span>${reference}</td><td>${actions}</td></tr>${productRows}`;
    }).join('');
    return `<div class="table-wrap"><table class="allocation-table core-allocation-table"><thead><tr>${sortTh('产品与配置','name',sorts.core)}${sortTh('份额','qty',sorts.core,true)}${sortTh('价格 / 元','price',sorts.core,true)}${sortTh('当前金额 / 元','market_value',sorts.core,true)}${sortTh('目标金额 / 元','weight',sorts.core,true)}${sortTh('配比偏离','absolute_deviation',sorts.core,true)}<th scope="col">操作</th></tr></thead><tbody>${rows}</tbody></table></div><details class="calculation-note"><summary>配比说明</summary><p>${basisNote}未达到重点高亮阈值时，${allocationToleranceNote}。${thresholdNote} 多产品配置按组内合计金额判断偏离。</p></details>`;
  }

  return { summaryPage, fundedStrategyPage, rotationBrief, statusBar, bindSort, bindReconciliation };
}
