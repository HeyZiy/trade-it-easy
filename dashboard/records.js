import { esc, finite } from './common.js';

import { number, price, money, reportDate, SIDES, isFundTrade, fundShares, shanghaiToday, dcaSourceLabel } from './dashboard-format.js';

import { custodyName } from './trading-accounts.js';

import { sortTh, nextSort, sortRows } from './table-sort.js';

export function createRecords({currentAccount, strategyName, fundDisplayName}) {
  const recordDisplays = new Map();
  let entryReceipt = '';

  function recordRows(view) {
    return view.id === 'etf' ? view.trades : [...(view.trades || [])].reverse();
  }

  function filterFields(rows,filters={}) {
    const account = currentAccount();
    const options = (values, selected, label) => [...new Set(values.filter(Boolean))].sort().map(value =>
      `<option value="${esc(value)}" ${value === selected ? 'selected' : ''}>${esc(label(value))}</option>`).join('');
    return `
        <label>交易日期起 <input type="date" name="start" value="${esc(filters.start || '')}"></label>
        <label>交易日期止 <input type="date" name="end" value="${esc(filters.end || '')}"></label>
        <label>代码或名称 <input type="search" name="code" size="12" value="${esc(filters.code || '')}"></label>
        <label>交易账户 <select name="account"><option value="">全部</option>${options(rows.flatMap(recordAccounts).concat(filters.account || []), filters.account, id => custodyName(account,id))}</select></label>
        <label>类型 <select name="type"><option value="">全部</option>${options(rows.map(recordType).concat(filters.type || []), filters.type, type => type === 'pending_assign' ? '在途申购归属划转' : SIDES[type] || type)}</select></label>
        <label>策略 <select name="strategy"><option value="">全部</option>${options([...rows.flatMap(owners),filters.strategy],filters.strategy,id=>strategyName(id)||id)}</select></label>
        <label>渠道 <select name="channel"><option value="">全部</option>${options(['listed','fund'],filters.channel,k=>k==='fund'?'场外':'场内')}</select></label>`;
  }

  function owners(row) {
    return [row.strategy || (isFundTrade(row.side)?'core':''), row.from_strategy, ...Object.keys(row.cash_allocations || {})];
  }

  function isFund(row) {
    return isFundTrade(row.side) || ['fund','pending'].includes(row.kind);
  }

  function productName(row) {
    if (!row.code) return '';
    if (isFund(row)) return fundDisplayName(row.code) || row.name || '场外基金';
    return currentAccount().positions.find(item=>item.code===row.code)?.name || row.name || row.code;
  }

  function recordSection(view) {
    const rows = recordRows(view);
    const display = recordDisplays.get(view.id);
    const filters = display?.filters || {};
    return `<section id="account-records" class="section" aria-labelledby="account-records-title" tabindex="-1" ${display?.expanded ? '' : 'hidden'}>
      <div class="section-heading"><h2 id="account-records-title">${view.id === 'etf' ? '账户流水' : '策略流水'}</h2>
        <div class="allocation-actions">
          <button type="button" id="batch-records" class="text-button">批量编辑</button>
          <button type="button" id="export-records" class="text-button">导出 CSV</button>
          <button type="button" id="close-records" class="text-button">收起流水</button>
        </div>
      </div>
      <div id="record-filters" class="allocation-actions">
        ${filterFields(rows,filters)}
        <button type="button" id="reset-record-filters" class="text-button">清除筛选</button>
      </div>
      <div class="section-heading">
        <span id="record-count" class="subtle" aria-live="polite"></span>
        <button type="button" id="all-records" class="text-button" hidden></button>
      </div>
      <div id="record-results"></div></section>`;
  }

  const recordType = row => row.kind === 'pending' ? 'pending_assign' : row.side;

  function recordAccounts(row) {
    if (!row.trading_account && ['cash_assign','cash_transfer'].includes(row.side)) return [];
    return [row.trading_account || 'unlocated', row.to_account].filter(Boolean);
  }

  function filterRecords(rows, {start, end, code, account, type, strategy, channel}) {
    const query = (code || '').trim().toLowerCase();
    return rows.filter(row => {
      const day = reportDate(subscriptionDay(row) || row.date);
      return (!start || day >= start) && (!end || day <= end)
        && (!query || [row.code,productName(row)].some(value=>String(value || '').toLowerCase().includes(query)))
        && (!strategy || owners(row).includes(strategy))
        && (!channel || (row.code && channel===(isFund(row)?'fund':'listed')))
        && (!account || recordAccounts(row).includes(account))
        && (!type || recordType(row) === type);
    });
  }

  function recordLabel(row) {
    if (row.kind === 'pending') return '在途申购归属划转';
    if (row.side === 'fund_redeem' && row.pending_id) return row.scheduled ? '赎回按预计日结转' : '场外赎回实收';
    if (['fund_buy', 'fund_pending', 'fund_confirm', 'fund_void'].includes(row.side)) {
      const account = currentAccount();
      const orderId = row.pending_id || row.voided_pending_id || row.id;
      const source = dcaSourceLabel(account.dca?.sources?.[orderId]) || '手动申购';
      const label = row.side === 'fund_pending'
        ? (account.fund_pending?.[row.id] ? '场外申购 · 待确认' : '场外申购扣款')
        : SIDES[row.side];
      return `${label} · ${source}`;
    }
    return SIDES[row.side] || row.side;
  }

  function subscriptionDay(row) {
    if (['fund_buy', 'fund_pending', 'fund_confirm'].includes(row.side)) return row.nav_date;
    if (row.side === 'fund_void') {
      return currentAccount().trades?.find(order => order.id === row.voided_pending_id)?.nav_date;
    }
  }

  function recordAmount(row) {
    if (row.side === 'fund_confirm') return null;
    return row.kind === 'fund' ? row.transfer_price : row.price ?? row.amount;
  }

  const recordFee = row => ['fund_pending', 'fund_buy'].includes(row.side) ? row.subscription_fee_amount ?? row.fee : row.fee;

  const recordCashAllocations = row => Object.entries(row.cash_allocations || {}).map(([key,amount]) =>
    `${strategyName(key) || key} ${price(amount)} 元`).join(' · ');

  function recordCsv(rows) {
    const account = currentAccount();
    const cells = [['交易日期','记账日','流水ID','关联订单ID','单位净值','类型','代码','交易账户','转入账户','来源策略','所属策略','份额','价格或金额 / 元','手续费 / 元','现金分配明细']];
    for (const row of rows) {
      const [source, destination] = recordAccounts(row);
      const orderId = row.pending_id || row.voided_pending_id || (subscriptionDay(row) || row.side === 'fund_redeem_pending' ? row.id : '');
      cells.push([subscriptionDay(row) || row.date, row.date, row.id, orderId, row.nav, recordLabel(row), row.code ? `'${row.code}` : '',
        source ? custodyName(account,source) : '', destination ? custodyName(account,destination) : '',
        strategyName(row.from_strategy) || row.from_strategy,
        strategyName(row.strategy) || row.strategy, row.qty, recordAmount(row), recordFee(row), recordCashAllocations(row)]);
    }
    const lines = cells.map(row => row.map(value => {
      const text = String(value ?? '');
      // Excel can evaluate formula-like text even when the CSV field is quoted.
      const safe = typeof value !== 'number' && /^(?:[\s\x00-\x1f]*[=+@-]|[\x09-\x0d])/u.test(text) ? `'${text}` : text;
      return `"${safe.replaceAll('"','""')}"`;
    }).join(','));
    return `\uFEFF${lines.join('\r\n')}\r\n`;
  }

  function recordTable(rows, sort) {
    if (!rows.length) return '<div class="empty">暂无流水</div>';
    const body = rows.map(row => {
      const fund = isFund(row);
      const name = productName(row);
      let detail = [name, row.code && name!==row.code ? row.code : '', strategyName(row.strategy || (isFundTrade(row.side) ? 'core' : ''))].filter(Boolean).join(' · ') || '账户资金';
      const account=currentAccount();
      if (row.side === 'assign') detail = [fund && name, row.code, `${strategyName(row.from_strategy)} → ${strategyName(row.strategy)}`].filter(Boolean).join(' · ');
      if (row.side === 'cash_transfer') detail = `${strategyName(row.from_strategy)} → ${strategyName(row.strategy)}`;
      if (row.side === 'cash_adjust') detail = `平台 ${custodyName(account,row.trading_account)} 对账差额${Object.entries(row.cash_allocations || {}).map(([key,amount])=>` · ${strategyName(key)||key} ${price(amount)} 元`).join('')}`;
      if (row.side === 'cash_assign') detail = recordCashAllocations(row);
      if (account.trading_accounts && (row.trading_account || !['cash_assign','cash_transfer'].includes(row.side))) {
        detail+=' · '+custodyName(account,row.trading_account);
        if (row.to_account) detail+=' → '+custodyName(account,row.to_account);
      }
      const orderId = row.side === 'fund_confirm' ? row.pending_id : row.side === 'fund_void' ? row.voided_pending_id
        : row.kind === 'pending' ? row.order_id : ['fund_pending','fund_buy'].includes(row.side) ? row.id : '';
      const immutable = ['fund_redeem_pending','fund_redeem_confirm','fund_redeem_void','fund_redeem_reschedule'].includes(row.side)
        || (row.side === 'fund_redeem' && row.pending_id && !row.receipt_only);
      const action = orderId ? `<button type="button" class="text-button" data-open-fund-order="${esc(orderId)}">查看申购</button>`
        : !immutable ? `<button type="button" class="text-button" data-edit-event="${esc(row.id)}">${row.receipt_only ? '更正实收' : '修改'}</button>${row.scheduled ? `<button type="button" class="text-button" data-edit-event="${esc(row.id)}" data-undo-credit>尚未到账</button>` : ''}` : '';
      const label = recordLabel(row);
      const recordPrice = recordAmount(row);
      const day = subscriptionDay(row) || row.date;
      const recorded = day !== row.date ? `<small>${row.side === 'fund_confirm' ? '确认' : '记账'} ${esc(row.date)}</small>` : '';
      const nav = row.side === 'fund_redeem_confirm' ? `<small>净值 ${esc(row.nav)} · ${esc(row.nav_date)} · 金额为计算净回款</small>`
        : row.side === 'fund_confirm' ? `<small>单位净值 ${esc(row.nav ?? '—')}</small>`
        : row.side === 'fund_redeem_reschedule' ? `<small>${row.expected_cash_date ? `预计 ${esc(row.expected_cash_date)}` : '已暂停自动结转'}</small>` : '';
      return `<tr><td>${esc(day)}${recorded}</td><td>${esc(label)}<small>${esc(detail)}</small>${nav}${action}</td><td class="num">${fund ? fundShares(row.qty) : number(row.qty)}</td><td class="num">${price(recordPrice)}</td><td class="num">${price(recordFee(row))}</td></tr>`;
      }).join('');
      return `<div class="table-wrap"><table><thead><tr>${sortTh('交易日期','date',sort)}<th scope="col">类型 / 明细</th>${sortTh('份额','qty',sort,true)}${sortTh('价格或金额 / 元','amount',sort,true)}${sortTh('手续费 / 元','fee',sort,true)}</tr></thead><tbody>${body}</tbody></table></div>`;
  }

  function sorted(rows,filters,sort) {
    return sortRows(filterRecords(rows,filters),sort,(row,key)=>key==='date' ? (subscriptionDay(row)||row.date)
      : key==='qty' ? row.qty : key==='amount' ? recordAmount(row) : recordFee(row));
  }

  function bindRecords(view, editRecordEvent, openLedger) {
    const viewId = view.id;
    if (!recordDisplays.has(viewId)) recordDisplays.set(viewId, {expanded:false, all:false, sort:{key:'date', dir:-1}});
    const display = recordDisplays.get(viewId);
    const trigger = document.querySelector('#account-records-link');
    const section = document.querySelector('#account-records');
    function setExpanded(expanded) {
      display.expanded = expanded;
      section.hidden = !expanded;
      trigger.textContent = expanded ? '收起流水' : '查看流水';
      trigger.setAttribute('aria-expanded', String(expanded));
      if (expanded) {
        section.focus({preventScroll:true});
        section.scrollIntoView();
      } else {
        trigger.focus();
      }
    }
    trigger.onclick = () => setExpanded(section.hidden);
    document.querySelector('#close-records').onclick = () => setExpanded(false);
    const controls = section.querySelector('#record-filters');
    const fields = [...controls.querySelectorAll('input, select')];
    const allRecords = section.querySelector('#all-records');
    const exportButton = section.querySelector('#export-records');
    const results = section.querySelector('#record-results');
    const rows = recordRows(view);
    let filtered;
    function updateResults() {
      display.filters = Object.fromEntries(fields.map(field => [field.name, field.value]));
      filtered = sorted(rows,display.filters,display.sort);
      allRecords.hidden = filtered.length <= 20;
      allRecords.textContent = display.all ? '只看最近 20 笔' : `查看全部 ${filtered.length} 笔`;
      exportButton.disabled = !filtered.length;
      section.querySelector('#record-count').textContent = `${filtered.length} 笔流水`;
      results.innerHTML = recordTable(display.all ? filtered : filtered.slice(0,20), display.sort);
    }
    controls.oninput = updateResults;
    section.querySelector('#batch-records').onclick=()=>openLedger(null,{
      filters:{...display.filters,...(viewId==='etf'?{}:{strategy:viewId})}, sort:display.sort
    }).catch(error=>{document.querySelector('#status').textContent=error.message;});
    document.querySelectorAll('[data-record-code]').forEach(button=>button.onclick=()=>{
      const lookup={code:button.dataset.recordCode,channel:button.dataset.recordChannel};
      for (const field of fields) field.value=lookup[field.name] || '';
      display.sort={key:'date',dir:-1};
      display.all=false;
      updateResults();
      setExpanded(true);
    });
    section.querySelector('#reset-record-filters').onclick = () => {
      for (const field of fields) field.value = '';
      updateResults();
    };
    allRecords.onclick = () => {
      display.all = !display.all;
      updateResults();
    };
    results.onclick = event => {
      const sortButton = event.target.closest('[data-sort-key]');
      if (sortButton) {
        display.sort = nextSort(display.sort, sortButton.dataset.sortKey, sortButton.closest('th').classList.contains('num'));
        updateResults();
        results.querySelector(`[data-sort-key="${display.sort.key}"]`).focus();
        return;
      }
      const button = event.target.closest('[data-edit-event]');
      if (button) editRecordEvent(button);
    };
    exportButton.onclick = () => {
      const url = URL.createObjectURL(new Blob([recordCsv(filtered)], {type:'text/csv;charset=utf-8'}));
      const link = document.createElement('a');
      link.href = url;
      link.download = `${viewId}-ledger-${shanghaiToday()}.csv`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    };
    updateResults();
  }

  function showEntryReceipt(eventId, editing) {
    const account = currentAccount();
    const row = account.trades.find(trade => trade.id === eventId);
    const confirmation = editing ? '已修改' : '已保存';
    const parts = [confirmation];
    if (row) {
      parts.push(row.side === 'fund_redeem' && row.pending_id ? recordLabel(row) : SIDES[row.side], row.code);
      if (finite(row.qty)) {
        const shares = row.kind === 'fund' || isFundTrade(row.side) ? fundShares(row.qty) : number(row.qty);
        parts.push(`${shares} 份`);
      } else if (finite(row.amount)) {
        parts.push(`${money(row.amount)} 元`);
      }
      if (row.side === 'fund_redeem' && row.pending_id && finite(row.qty)) parts.push(`实收 ${money(row.amount)} 元`);
      const owner = strategyName(row.strategy);
      parts.push(row.from_strategy ? `${strategyName(row.from_strategy)} → ${owner}` : owner);
      if (account.fund_pending?.[eventId]) parts.push('待确认');
      if (account.fund_redeem_pending?.[eventId]) parts.push(row.auto_confirm && row.redemption_rate != null ? '待净值自动确认' : '待补记实收');
      if (row.side === 'fund_redeem_reschedule') parts.push(row.expected_cash_date ? `预计 ${row.expected_cash_date}` : '暂停自动结转');
    }
    entryReceipt = parts.filter(Boolean).join(' · ');
    const message = document.querySelector('#entry-receipt') || document.querySelector('#status');
    message.textContent = entryReceipt;
    return entryReceipt;
  }

  function recordsExpanded(view) {
    return recordDisplays.get(view.id)?.expanded || false;
  }

  function receiptText() {
    return entryReceipt;
  }

  function clearReceipt() {
    entryReceipt = '';
  }

  return { ledgerTools:{filterFields,sorted,productName}, recordSection, bindRecords, recordsExpanded, receiptText, clearReceipt, showEntryReceipt };
}
