import { esc, accountRequest, sortTh, nextSort, sortRows } from './ui-core.js';
import { API } from './endpoints.js';
import { money, fundShares, dcaSourceLabel } from './dashboard-format.js';
import { custodyName } from './trading-accounts.js';



export function createFundOrders({currentAccount, fundDisplayName, openFundTrade, openFundVoid, openSellReminder}) {
  const filters = {code:'', status:'active', sort:{key:'date', dir:-1}};
  let selectedId;
  const statuses = {active:'有效申购', deleted:'已删除', voided:'已撤销登记', all:'全部'};
  const day = order => order.row.date;
  const state = order => order.deleted ? 'deleted' : order.voided ? 'voided' : 'active';

  function ordersFor(account) {
    const orders = new Map();
    function collect(events, deleted) {
      for (const row of events) {
        if (['fund_buy','fund_pending'].includes(row.side)) orders.set(row.id, {row, events:[row], deleted});
      }
      for (const event of events) {
        const id = event.side==='fund_confirm' ? event.pending_id : event.side==='fund_void' ? event.voided_pending_id : event.kind==='pending' ? event.order_id : null;
        const order = orders.get(id);
        if (!order) continue;
        order.events.push(event);
        if (event.side==='fund_confirm') order.confirmation=event;
        if (event.side==='fund_void') order.voided=true;
      }
    }
    collect(account.trades || []);
    for (const deletion of account.deleted_subscriptions || []) collect(deletion.events, deletion.date);
    return orders;
  }

  function render() {
    const account = currentAccount();
    const orders = ordersFor(account);
    if (filters.status==='active' && orders.get(selectedId)?.deleted) filters.status='all';
    const content = document.querySelector('#fund-orders-content');
    content.innerHTML = `<div class="allocation-actions">
      <label>基金代码 <input type="search" id="fund-orders-code" value="${esc(filters.code)}"></label>
      <label>记录范围 <select id="fund-orders-status">${Object.entries(statuses).map(([key,label])=>`<option value="${key}" ${filters.status===key ? 'selected' : ''}>${label}</option>`).join('')}</select></label>
      </div><div id="fund-orders-results" class="table-wrap"></div><p class="warning" role="alert" hidden></p>`;
    const results = content.querySelector('#fund-orders-results');
    const error = content.querySelector('[role=alert]');
    function update() {
      const rows = sortRows([...orders.values()].filter(order => (filters.status==='all' || state(order)===filters.status) && order.row.code.includes(filters.code)), filters.sort,
        (order, key) => key === 'date' ? day(order) : key === 'amount' ? order.row.amount : (order.confirmation?.qty ?? order.row.qty));
      results.innerHTML = rows.length ? `<table><thead><tr>${sortTh('申购日期','date',filters.sort)}<th scope="col">基金 / 平台</th>${sortTh('扣款 / 元','amount',filters.sort,true)}${sortTh('确认份额','qty',filters.sort,true)}<th scope="col">状态</th><th scope="col">操作</th></tr></thead><tbody>${rows.map(order => {
        const {row, confirmation, deleted, events} = order;
        const active = state(order)==='active';
        const target = confirmation || account.fund_pending?.[row.id] || row;
        const lot = active && (confirmation || row.side==='fund_buy')
          ? (account.fund_lots?.lots || []).find(item => item.lot_id === row.id)
          : null;
        const pendingStatus = target.estimated_confirm_date ? `待确认份额<small>预计 ${esc(target.estimated_confirm_date)}</small>` : '待确认份额';
        const status = active ? (confirmation || row.side==='fund_buy' ? (lot ? `已确认 · 持有 ${lot.held_days} 天` : '已确认') : pendingStatus) : statuses[state(order)];
        const source = dcaSourceLabel(account.dca?.sources?.[row.id]);
        const platform = account.trading_accounts ? custodyName(account,target.trading_account) : '';
        const originalDay = row.side === 'fund_buy' ? row.original_buy_date || row.nav_date || row.date : '';
        const detail = [...events].sort((a,b)=>a.date.localeCompare(b.date)).map(event => {
          const label = event.side==='fund_buy' ? '纳入账户' : event.kind==='pending' ? '在途归属划转' : event.side==='fund_confirm' ? '份额入账' : event.side==='fund_void' ? '撤销登记' : '登记申购';
          return `<li>${esc(event.date)} · ${label}${event.nav == null ? '' : ` · 单位净值 ${esc(event.nav)}`}</li>`;
        }).join('');
        return `<tr><td>${esc(day(order))}</td><td>${esc(fundDisplayName(row.code) || row.code)}<small>${esc([row.code,platform].filter(Boolean).join(' · '))}</small></td><td class="num">${money(row.amount)}</td><td class="num">${fundShares(confirmation?.qty ?? row.qty)}</td><td>${status}</td><td>${active ? `<button type="button" class="text-button" data-order-edit="${esc(row.id)}">${row.side==='fund_buy'?'修改持仓':'修改申购'}</button>${lot ? ` <button type="button" class="text-button" data-order-remind="${esc(row.id)}">预约卖出</button>` : ''} <button type="button" class="text-button fund-void-action" data-order-delete="${esc(row.id)}">删除申购</button>` : ''}<details ${selectedId===row.id?'open':''}><summary>流水详情</summary><ul>${source?`<li>${esc(source)}</li>`:''}${originalDay?`<li>原始买入日 ${esc(originalDay)}</li>`:''}${row.nav_date?`<li>净值日 ${esc(row.nav_date)}</li>`:''}${lot ? `<li>持有期起算日 ${esc(lot.confirm_date)} · T+${esc(lot.confirm_lag)}</li>` : ''}${detail}${deleted?`<li>${esc(deleted)} · 删除申购</li>`:''}</ul></details></td></tr>`;
      }).join('')}</tbody></table>` : '<p class="empty">暂无符合条件的申购</p>';
    }
    content.querySelector('#fund-orders-code').oninput = event => {filters.code=event.target.value.trim();update();};
    content.querySelector('#fund-orders-status').onchange = event => {filters.status=event.target.value;update();};
    results.onclick = async event => {
      const sort=event.target.closest('[data-sort-key]');
      if (sort) {
        const key=sort.dataset.sortKey;
        filters.sort=nextSort(filters.sort, key, sort.closest('th').classList.contains('num'));
        update();
        results.querySelector(`[data-sort-key="${key}"]`).focus();
        return;
      }
      const edit=event.target.closest('[data-order-edit]');
      const remind=event.target.closest('[data-order-remind]');
      const remove=event.target.closest('[data-order-delete]');
      const button=edit || remind || remove;
      if (!button) return;
      selectedId=(edit || remind || remove).dataset[edit ? 'orderEdit' : remind ? 'orderRemind' : 'orderDelete'];
      const order=orders.get(selectedId);
      const target=order.confirmation || order.row;
      if (remind) {
        const lot = (account.fund_lots?.lots || []).find(item => item.lot_id === selectedId);
        if (lot && openSellReminder) openSellReminder(account, lot.code, lot.strategy, {lot});
        return;
      }
      button.disabled=true;
      error.hidden=true;
      try {
        if (edit) {
          const context=await accountRequest(API.etf.eventContext,{revision:account.revision,event_id:target.id});
          openFundTrade({...account,...context},context.event.side,context.event.code,context.event.strategy || 'core',context.event);
        } else openFundVoid(account,account,{...target,subscription_date:order.row.date},'delete-subscription');
      } catch (failure) {
        error.textContent=failure.message;
        error.hidden=false;
      } finally {button.disabled=false;}
    };
    update();
  }

  let opener = '';
  function openerSelector(target) {
    if (!target || !(target instanceof HTMLElement)) return '';
    if (target.id) return `#${CSS.escape(target.id)}`;
    if (target.dataset.openFundOrderCode) return `[data-open-fund-order-code="${CSS.escape(target.dataset.openFundOrderCode)}"]`;
    if (target.hasAttribute('data-open-fund-order')) return `[data-open-fund-order="${CSS.escape(target.dataset.openFundOrder)}"]`;
    return '';
  }
  function restoreFocus() {
    const selector = opener;
    opener = '';
    if (!selector) return;
    const match = document.querySelector(selector);
    const target = match && match.getClientRects().length ? match : document.querySelector('#tabs [aria-selected="true"]');
    target?.focus({preventScroll: true});
  }

  function open(orderId, {code = '', trigger = null} = {}) {
    selectedId=orderId;
    opener = openerSelector(trigger || document.activeElement);
    Object.assign(filters,{code,status:orderId || code ? 'all' : 'active',sort:{key:'date',dir:-1}});
    const dialog=document.querySelector('#fund-orders-dialog');
    dialog.onclose=restoreFocus;
    document.querySelector('#fund-orders-close').onclick=()=>dialog.close();
    render();
    if (!dialog.open) dialog.showModal();
    if (orderId) dialog.querySelector('details[open]')?.scrollIntoView({block:'nearest'});
  }

  function refresh() {
    if (!document.querySelector('#fund-orders-dialog').open) return;
    render();
  }

  return {open, refresh};
}
