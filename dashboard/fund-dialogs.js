import { esc, finite, accountRequest } from './ui-core.js';
import { API } from './endpoints.js';
import { money, fundShares, shanghaiToday, dcaSourceLabel } from './dashboard-format.js';
import { custodyName } from './trading-accounts.js';
import { createDialogSession } from './draft-dialog.js';
import { createFundTradeDialog } from './fund-trade-dialog.js';
import { createDcaPlansDialog } from './dca-plans-dialog.js';
import { createSellReminderDialog } from './sell-reminder-dialog.js';

export function createFundDialogs({
  currentAccount, ownerViews, strategyOptions, strategyName, fundDisplayName, reloadAccount, showEntryReceipt, openFundOrders,
}) {
  let fundVoidReceipt;

  function sellReminderSection(view) {
    const account = currentAccount();
    const reminders = (account.sell_reminders || []).filter(item => view.id === 'etf' || item.strategy === view.id);
    if (!reminders.length) return '';
    const rows = reminders.map(item => {
      const name = fundDisplayName(item.code) || item.code;
      const where = [item.code, strategyName(item.strategy), account.trading_accounts && custodyName(account, item.trading_account)]
        .filter(Boolean).join(' · ');
      const badgeText = item.due_today ? '已到期可卖' : item.due_next_trade_day ? '明日15:00前可卖'
        : `还有 ${item.days_remaining} 天`;
      const statusHtml = item.due_today || item.due_next_trade_day
        ? `<span class="reminder-badge is-due">${esc(badgeText)}</span>`
        : `<span class="subtle">${esc(badgeText)}</span>`;
      const scopeText = item.planned_scope === 'custom' && finite(item.planned_qty)
        ? `${fundShares(item.planned_qty)} 份`
        : item.planned_scope === 'lot' && finite(item.planned_qty)
          ? `批次 ${fundShares(item.planned_qty)} 份`
          : '全部可卖份额';
      const feeText = finite(item.target_fee_rate) ? ` · 目标费率 ${item.target_fee_rate}%` : '';
      const button = (action, label, extra = '') =>
        `<button type="button" class="text-button${extra}" data-reminder-${action}="${esc(item.id)}">${label}</button>`;
      return `<tr><td>${esc(name)}<small>${esc(where)}</small><small class="pending-fund-mobile">${esc(item.remind_date)} · ${esc(scopeText)}</small></td><td class="num">${esc(item.remind_date)}<small>买入 ${esc(item.buy_date)}</small></td><td class="num">满 ${item.target_days} 天<small>已持有 ${item.held_days} 天</small></td><td>${statusHtml}<small>${esc(scopeText)}${esc(feeText)}${item.note ? ` · ${esc(item.note)}` : ''}</small><div class="pending-fund-actions">${button('redeem', '去赎回')}${button('edit', '修改')}${button('delete', '取消预约', ' fund-void-action')}</div></td></tr>`;
    }).join('');
    return `<section id="fund-sell-reminders" class="section"><div class="section-heading"><h2>预约卖出</h2></div><div class="table-wrap"><table class="pending-fund-table"><thead><tr><th scope="col">基金</th><th scope="col" class="num">提醒日</th><th scope="col" class="num">持有期</th><th scope="col">状态 / 操作</th></tr></thead><tbody>${rows}</tbody></table></div></section>`;
  }

  function pendingFundSection(account, recordedToday = account.dca?.recorded_today || []) {
    const autoNote = recordedToday.length
      ? `<p class="subtle">${esc(`今日已自动记账 ${recordedToday.length} 笔（净值日 ${[...new Set(recordedToday)].join('、')}）`)}</p>`
      : '';
    return autoNote + sellReminderSection(account) + pendingRedemptionSection(account);
  }

  function fundVoidStatus(view, side) {
    const message = fundVoidReceipt?.view === view.id && fundVoidReceipt.side === side ? fundVoidReceipt.message : '';
    return message ? `<p id="fund-void-receipt" class="entry-success" role="status" tabindex="-1">${esc(message)}</p>` : '';
  }

  function pendingRedemptionSection(view) {
    const account = currentAccount();
    const orders = [...Object.values(account.fund_redeem_pending || {}), ...Object.values(account.fund_redeem_receivables || {})]
      .filter(order => view.id === 'etf' || order.strategy === view.id);
    const receipt = fundVoidStatus(view, 'fund_redeem_void');
    if (!orders.length && !receipt) return '';
    const rows = orders.map(order => {
      const confirmed = !!order.confirmed_date;
      const status = confirmed ? `在途 · ${money(order.amount)} 元`
        : order.auto_confirm && order.redemption_rate != null ? '待净值确认' : '待补记实收';
      const details = confirmed ? (order.expected_cash_date ? `预计 ${order.expected_cash_date}，到日结转` : '未设预计到账日')
        : [order.nav_date && `净值日 ${order.nav_date}`, order.auto_confirm && order.redemption_rate != null && `费率 ${order.redemption_rate}%`].filter(Boolean).join(' · ');
      const button = (action, label, extra = '') => `<button type="button" class="text-button${extra}" data-redeem-${action}="${esc(order.id)}">${label}</button>`;
      return `<tr><td>${esc(fundDisplayName(order.code) || order.code)}<small>${esc([order.code, strategyName(order.strategy), account.trading_accounts && custodyName(account, order.trading_account)].filter(Boolean).join(' · '))}</small><small class="pending-fund-mobile">${esc(order.date)} · ${fundShares(order.qty)} 份</small></td><td class="num">${esc(order.date)}</td><td class="num">${fundShares(order.qty)}</td><td>${esc(status)}${details ? `<small>${esc(details)}</small>` : ''}<div class="pending-fund-actions">${confirmed && order.auto_confirm ? button('schedule', order.expected_cash_date ? '调整到账日' : '设置到账日') : ''}${button('receipt', '补记实收')}${!confirmed ? button('void', '撤销登记', ' fund-void-action') : ''}</div></td></tr>`;
    }).join('');
    return `<section id="fund-redemptions" class="section"><div class="section-heading"><h2>赎回进度</h2></div>${receipt}${rows ? `<div class="table-wrap"><table class="pending-fund-table"><thead><tr><th scope="col">基金</th><th scope="col" class="num">申请日</th><th scope="col" class="num">赎回份额</th><th scope="col">状态 / 操作</th></tr></thead><tbody>${rows}</tbody></table></div>` : ''}</section>`;
  }

  function openFundVoid(account, view, order, side) {
    const dialog = document.querySelector('#fund-void-dialog');
    const form = document.querySelector('#fund-void-form');
    const error = document.querySelector('#fund-void-error');
    const save = document.querySelector('#fund-void-save');
    const cancel = document.querySelector('#fund-void-cancel');
    const deleting = side === 'delete-subscription';
    const name = fundDisplayName(order.code);
    const product = name ? `${name}（${order.code}）` : order.code;
    const strategy = strategyName(order.strategy);
    const dcaSource = deleting && account.dca?.sources?.[order.pending_id || order.id];
    const date = deleting
      ? `${dcaSource ? '扣款日' : order.side === 'fund_buy' ? '纳入账户日' : '申购日'} ${order.subscription_date || order.date}`
      : `申请日 ${order.date}`;
    const type = deleting ? '申购' : '赎回预登记';
    const amount = deleting ? `${money(order.amount)} 元` : `${fundShares(order.qty)} 份`;
    const location = account.trading_accounts && custodyName(account, order.trading_account);
    const impact = deleting
      ? '请确认这笔申购是误录。删除后会一并移除扣款登记及份额确认，并按剩余流水重算现金、份额和成本。'
      : `撤销登记后，将释放预登记占用的 ${amount}，策略现金不变。`;
    const action = deleting ? '删除' : '撤销';
    const shares = deleting && finite(order.qty) ? `${fundShares(order.qty)} 份` : '';
    const source = deleting ? dcaSourceLabel(dcaSource) || '手动申购' : '';
    document.querySelector('#fund-void-title').textContent = `${action}${type}`;
    document.querySelector('#fund-void-order').textContent = [product, strategy, location, source, date, amount, shares].filter(Boolean).join(' · ');
    document.querySelector('#fund-void-impact').textContent = impact;
    error.hidden = true;
    save.textContent = `确认${action}`;
    save.disabled = deleting;
    cancel.textContent = '取消';
    cancel.disabled = false;

    const session = createDialogSession(dialog);
    const payload = {request_id: session.requestId, revision: account.revision};
    if (deleting) {
      accountRequest(API.etf.eventPreviewDeleteSubscription, {revision: account.revision, event_id: order.id}).then(() => {
        if (session.isCurrent()) save.disabled = false;
      }).catch(failure => {
        if (!session.isCurrent()) return;
        error.textContent = failure.message;
        error.hidden = false;
      });
    }
    if (deleting) payload.event_id = order.id;
    else Object.assign(payload, {side, voided_pending_id: order.id, date: shanghaiToday()});
    cancel.onclick = () => session.close();
    form.onsubmit = async event => {
      event.preventDefault();
      if (session.saving || save.disabled) return;
      session.saving = true;
      save.disabled = true;
      cancel.disabled = true;
      error.hidden = true;
      try {
        if (!session.saved) {
          await accountRequest(deleting ? API.etf.eventDeleteSubscription : API.etf.event, payload);
          session.session.saved = true;
          if (!deleting) {
            fundVoidReceipt = {view: view.id, side, message: `${product} · ${type}已撤销。已释放 ${amount}。`};
          }
        }
        await reloadAccount();
        dialog.close();
        if (deleting) {
          document.querySelector('#status').textContent = `${product} · 申购已删除`;
          const target = document.querySelector('#fund-orders-dialog[open] #fund-orders-status') || document.querySelector('#tabs [aria-selected="true"]');
          target?.focus({preventScroll: true});
        } else document.querySelector('#fund-void-receipt')?.focus();
      } catch (failure) {
        error.textContent = session.saved ? `已${action}，账户刷新失败。请点击「刷新账户」核对。` : failure.message;
        error.hidden = false;
        if (session.saved) {
          save.textContent = '刷新账户';
          cancel.textContent = '关闭';
        }
      } finally {
        session.saving = false;
        save.disabled = false;
        cancel.disabled = false;
      }
    };
    dialog.showModal();
  }

  function openRedemptionSchedule(account, order, credited = null) {
    const dialog = document.querySelector('#redemption-schedule-dialog');
    const form = document.querySelector('#redemption-schedule-form');
    const input = form.elements.namedItem('expected_cash_date');
    const cancel = form.elements.namedItem('cancel');
    const error = form.querySelector('[role=alert]');
    const save = form.querySelector('[type=submit]');
    const today = shanghaiToday();
    const label = credited ? '退回待到账' : '保存预计到账日';
    const session = createDialogSession(dialog);
    form.reset();
    document.querySelector('#redemption-schedule-title').textContent = credited ? label : '调整预计到账日';
    const identity = [fundDisplayName(order.code) || order.code, order.code, strategyName(order.strategy),
      account.trading_accounts && custodyName(account, order.trading_account)].filter(Boolean).join(' · ');
    document.querySelector('#redemption-schedule-help').textContent = `${identity}。${credited
      ? `将 ${money(credited.amount)} 元从现金退回在途，不改赎回份额。` : '有净回款后，按预计到账日自动结转。'}留空暂停自动结转。`;
    input.min = order.nav_date > today ? order.nav_date : today;
    input.value = !credited && order.expected_cash_date >= input.min ? order.expected_cash_date : '';
    input.disabled = false;
    input.setCustomValidity('');
    error.hidden = true;
    save.disabled = false;
    save.textContent = label;
    const checkSchedule = (immediate = false) => session.runPreview(async isStale => {
      try {
        const data = await accountRequest(API.etf.eventPreview, {
          revision: account.revision,
          event_id: credited?.id || null,
          payload: {
            side: 'fund_redeem_reschedule',
            date: credited?.date || today,
            pending_id: order.id,
            expected_cash_date: input.value || null,
            _credited: Boolean(credited),
          },
        });
        if (!isStale()) input.setCustomValidity(data.validation_error || '');
      } catch {
        // 提交时由后端最终校验
      }
    }, {immediate});
    input.oninput = () => {
      session.resetRequestId();
      error.hidden = true;
      checkSchedule();
    };
    cancel.onclick = () => session.close();
    form.onsubmit = async event => {
      event.preventDefault();
      if (session.saving) return;
      await checkSchedule(true);
      if (!session.saved && !form.reportValidity()) return;
      session.saving = save.disabled = input.disabled = true;
      error.hidden = true;
      try {
        if (!session.saved) {
          const payload = {
            request_id: session.requestId,
            revision: account.revision,
            side: 'fund_redeem_reschedule',
            date: credited?.date || today,
            pending_id: order.id,
            expected_cash_date: input.value || null,
          };
          if (credited) payload.event_id = credited.id;
          await accountRequest(credited ? API.etf.eventEdit : API.etf.event, payload);
          session.saved = true;
        }
        await reloadAccount();
        dialog.close();
        showEntryReceipt(credited?.id || session.requestId, !!credited);
      } catch (failure) {
        error.textContent = session.saved ? '到账安排已保存。请刷新账户核对。' : failure.message;
        error.hidden = false;
      } finally {
        session.saving = save.disabled = false;
        input.disabled = session.saved;
        save.textContent = session.saved ? '刷新账户' : label;
      }
    };
    dialog.showModal();
    input.focus();
  }

  let openSellReminder;
  const openFundTrade = createFundTradeDialog({
    ownerViews, strategyOptions, strategyName, fundDisplayName, reloadAccount, showEntryReceipt,
    openSellReminder: (...args) => openSellReminder(...args),
  });
  openSellReminder = createSellReminderDialog({fundDisplayName, reloadAccount, openFundTrade});
  const openDcaPlans = createDcaPlansDialog({
    currentAccount, ownerViews, strategyOptions, strategyName, fundDisplayName, reloadAccount, openFundTrade, openFundOrders,
  });

  return { pendingFundSection, openFundVoid, openFundTrade, openRedemptionSchedule, openDcaPlans, openSellReminder };
}
