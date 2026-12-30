import { esc, finite, accountRequest, sortTh, nextSort, sortRows } from './ui-core.js';

import { API } from './endpoints.js';

import { money, SIDES, acceptsFunds, fundShares, shanghaiToday, dcaSourceLabel } from './dashboard-format.js';

import { custodyName, renderCustodySelect } from './trading-accounts.js';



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

  async function fillFundName(dialog, session, input, hint, state) {
    const code = input.value;
    if (code === state.code) return;
    state.code = code;
    hint.textContent = fundDisplayName(code) || '';
    hint.hidden = !hint.textContent;
    if (hint.textContent || !/^\d{6}$/.test(code)) return;
    try {
      const {names} = await accountRequest(API.etf.fundNames, {codes: [code]});
      if (dialog.open && dialog.dataset.session === session && input.value === code) {
        hint.textContent = names[code] || '';
        hint.hidden = !hint.textContent;
      }
    } catch {
      // 简称查询失败不影响表单操作。
    }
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

    const payload = {request_id: crypto.randomUUID(), revision: account.revision};
    dialog.dataset.preview = payload.request_id;
    if (deleting) {
      accountRequest(API.etf.eventPreviewDeleteSubscription, {revision: account.revision, event_id: order.id}).then(() => {
        if (dialog.dataset.preview === payload.request_id) save.disabled = false;
      }).catch(failure => {
        if (dialog.dataset.preview !== payload.request_id) return;
        error.textContent = failure.message;
        error.hidden = false;
      });
    }
    if (deleting) payload.event_id = order.id;
    else Object.assign(payload, {side, voided_pending_id: order.id, date: shanghaiToday()});
    let saving = false, saved = false;
    cancel.onclick = () => dialog.close();
    dialog.oncancel = event => { if (saving) event.preventDefault(); };
    form.onsubmit = async event => {
      event.preventDefault();
      if (saving || save.disabled) return;
      saving = true;
      save.disabled = true;
      cancel.disabled = true;
      error.hidden = true;
      try {
        if (!saved) {
          await accountRequest(deleting ? API.etf.eventDeleteSubscription : API.etf.event, payload);
          saved = true;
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
        error.textContent = saved ? `已${action}，账户刷新失败。请点击「刷新账户」核对。` : failure.message;
        error.hidden = false;
        if (saved) {
          save.textContent = '刷新账户';
          cancel.textContent = '关闭';
        }
      } finally {
        saving = false;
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
    let saving = false, saved = false, requestId = crypto.randomUUID(), seq = 0, timer;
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
    const checkSchedule = async () => {
      const mySeq = ++seq;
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
        if (mySeq === seq && dialog.open) input.setCustomValidity(data.validation_error || '');
      } catch {
        // 提交时由后端最终校验
      }
    };
    input.oninput = () => {
      requestId = crypto.randomUUID();
      error.hidden = true;
      clearTimeout(timer);
      timer = setTimeout(checkSchedule, 80);
    };
    cancel.onclick = () => { if (!saving) dialog.close(); };
    dialog.oncancel = event => { if (saving) event.preventDefault(); };
    form.onsubmit = async event => {
      event.preventDefault();
      if (saving) return;
      clearTimeout(timer);
      await checkSchedule();
      if (!saved && !form.reportValidity()) return;
      saving = save.disabled = input.disabled = true;
      error.hidden = true;
      try {
        if (!saved) {
          const payload = {
            request_id: requestId,
            revision: account.revision,
            side: 'fund_redeem_reschedule',
            date: credited?.date || today,
            pending_id: order.id,
            expected_cash_date: input.value || null,
          };
          if (credited) payload.event_id = credited.id;
          await accountRequest(credited ? API.etf.eventEdit : API.etf.event, payload);
          saved = true;
        }
        await reloadAccount();
        dialog.close();
        showEntryReceipt(credited?.id || requestId, !!credited);
      } catch (failure) {
        error.textContent = saved ? '到账安排已保存。请刷新账户核对。' : failure.message;
        error.hidden = false;
      } finally {
        saving = save.disabled = false;
        input.disabled = saved;
        save.textContent = saved ? '刷新账户' : label;
      }
    };
    dialog.showModal();
    input.focus();
  }

  function openFundTrade(account, side, code, strategy, edit = null, receipt = null, installment = null, reminder = null, accountHint = '', existingHolding = false) {
    const dialog = document.querySelector('#fund-dialog');
    const form = document.querySelector('#fund-form');
    const fields = document.querySelector('#fund-fields');
    const save = document.querySelector('#fund-save');
    const error = document.querySelector('#fund-error');
    const preview = document.querySelector('#fund-preview');
    const field = name => form.elements.namedItem(name);
    const buy = side !== 'fund_redeem';
    const registerRedemption = !buy && !edit && !receipt;
    const linkedRedemption = receipt || (edit?.receipt_only ? account.fund_redeem_receivables?.[edit.pending_id] : null);
    const confirmedRedemption = !!linkedRedemption?.confirmed_date;
    const historical = side === 'fund_buy' && (!!edit || existingHolding);
    const pending = side === 'fund_pending' || (side === 'fund_buy' && !historical);
    const confirming = side === 'fund_confirm';
    const originalDay = field('original_buy_date');
    const navDay = field('nav_date');
    let manualNavDay = !!edit?.nav_date || !!installment;
    const accountFee = pending && !edit ? account.fund_subscription_fee : null;
    const options = document.querySelector('#fund-buy-tools');
    const redemptionOptions = document.querySelector('#fund-redemption-tools');
    const redemptionNav = field('redemption_nav_date');
    const summary = document.querySelector('#fund-quick-summary');
    const redeemSummary = document.querySelector('#fund-redeem-summary');
    const redeemAvail = document.querySelector('#fund-redeem-avail');
    const redeemLotsBox = document.querySelector('#fund-redeem-lots');
    const redeemQuick = document.querySelector('#fund-redeem-quick');
    const redeemFeeWarn = document.querySelector('#fund-redeem-fee-warn');
    const switchRemindBtn = document.querySelector('#fund-redeem-switch-remind');
    const fundName = document.querySelector('#fund-name');
    const fetchNav = document.querySelector('#fund-fetch-nav');
    const recalcQty = document.querySelector('#fund-recalc-qty');
    let manualQty = !!edit, fetchedNavKey, feeCode, manualRedemptionNav = false, lastPreview = null, seq = 0, timer;
    const nameState = {};
    let saving = false, saved = false, requestId = crypto.randomUUID();
    const today = shanghaiToday();
    const session = crypto.randomUUID();
    dialog.dataset.session = session;
    form.reset();
    for (const input of form.querySelectorAll('input')) input.setCustomValidity('');
    const switchMode = document.querySelector('#fund-switch-mode');
    switchMode.hidden = !buy || !!edit || !!installment;
    switchMode.textContent = historical ? '改为普通申购' : '登记已有持仓';
    switchMode.onclick = () => {
      dialog.close();
      openFundTrade(account, 'fund_buy', code, strategy, null, null, null, null, accountHint, !historical);
    };
    field('trading_account').replaceChildren();
    field('trading_account').value = '';
    const owner = field('strategy');
    const fundOwners = ownerViews().filter(acceptsFunds);
    const holders = fundOwners.filter(row => account.strategy_fund_positions?.[row.id]?.[code]?.qty > 0);
    const choices = strategy ? fundOwners.filter(row => row.id === strategy) : buy ? fundOwners : holders;
    owner.innerHTML = `<option value="">请选择策略</option>${strategyOptions(choices)}`;
    owner.value = strategy || (holders.length === 1 ? holders[0].id : buy && !holders.length ? 'core' : '');
    owner.disabled = !!strategy;
    fields.disabled = false;
    save.disabled = false;
    fetchNav.disabled = false;
    const saveLabel = installment ? '确认补记' : edit ? '保存修改' : receipt ? '补记实收' : registerRedemption ? '保存赎回' : '保存记账';
    save.textContent = saveLabel;
    error.hidden = true;
    const installmentTitle = installment?.row.restoration_terms ? '重新补记定投' : '手动补记定投';
    document.querySelector('#fund-title').textContent = installment ? installmentTitle : edit?.receipt_only ? '更正赎回实收'
      : historical ? (edit ? '修改已有持仓' : '登记已有持仓')
      : confirming ? '修改已确认申购' : edit ? `修改${SIDES[side]}` : receipt ? '补记赎回实收' : SIDES[side];
    document.querySelector('#fund-help').textContent = installment
      ? (installment.row.possible_manual ? '账本已有同日同额的手动申购。请核对基金 App，确认这笔扣款尚未登记后再补记。' : '请先核对基金 App 的实际扣款。扣款计入在途资金，之后按公布净值确认份额。')
      : historical ? '纳入账户当天扣减现金并计入份额。原始买入日用于计算持有期。'
      : pending ? '按申购日期扣款。到确认日且查到对应净值后自动入账。跨日受理可调整净值日。'
      : confirming ? `份额已于 ${edit.date} 入账。修改申购日期会移动扣款流水，确认份额默认保留。` : reminder
      ? `由预约卖出转入赎回（买入 ${reminder.buy_date} · 目标满 ${reminder.target_days} 天）；保存后将自动完结该预约提醒。`
      : registerRedemption
      ? '填了赎回费率后，查到净值日公布净值即自动扣份额并入账成可用现金；费率未知可留空，事后补记实收。'
      : confirmedRedemption ? `按净值算得 ${money(linkedRedemption.amount)} 元。请填平台实际到账金额及日期；不会重复扣份额。`
      : '请按平台实际到账金额记账。';
    redemptionOptions.hidden = !registerRedemption;
    redemptionOptions.open = false;
    redemptionNav.disabled = !registerRedemption;
    redemptionNav.oninvalid = () => { redemptionOptions.open = true; };
    field('redemption_rate').parentElement.hidden = !registerRedemption;
    field('redemption_rate').disabled = !registerRedemption;
    document.querySelector('#fund-amount-label').textContent = historical ? '纳入金额 / 元' : buy ? '实际扣款 / 元' : '实际到账 / 元';
    field('amount').parentElement.hidden = registerRedemption;
    field('amount').disabled = registerRedemption;
    document.querySelector('#fund-qty-label').textContent = historical ? '持有份额' : buy ? '确认份额' : '赎回份额';
    options.hidden = !buy || !!installment;
    options.open = false;
    document.querySelector('#fund-buy-tools-label').textContent = historical ? '纳入时估值' : '高级选项';
    document.querySelector('#fund-fee-kind-field').hidden = !pending || !!accountFee;
    summary.hidden = !pending && !confirming;
    redeemSummary.hidden = !registerRedemption;
    redeemQuick.hidden = !registerRedemption;
    redeemFeeWarn.hidden = true;
    redeemLotsBox.hidden = true;
    switchRemindBtn.hidden = true;
    document.querySelector('#fund-code-field').hidden = (pending || registerRedemption) && !!code && !edit;
    document.querySelector('#fund-record-day-label').textContent = historical ? '纳入账户日' : installment ? '定投扣款日'
      : buy ? '申购日期' : linkedRedemption ? '到账日期' : '赎回日期';
    originalDay.disabled = !historical;
    originalDay.parentElement.hidden = !historical;
    document.querySelector('#fund-qty-field').hidden = pending || confirmedRedemption;
    document.querySelector('#fund-nav-field').hidden = pending;
    document.querySelector('#fund-nav-day-label').textContent = historical ? '估值对应日期' : '适用净值日';
    navDay.parentElement.hidden = !!installment;
    navDay.oninvalid = () => { options.open = true; };
    field('nav').oninvalid = () => { options.open = true; };
    fetchNav.hidden = pending;
    field('qty').disabled = pending || confirmedRedemption;
    field('fee_kind').disabled = !pending || !!accountFee;
    field('nav_date').disabled = !buy;
    field('nav').disabled = !buy || pending;
    field('code').value = code || '';
    const editingDca = pending && !!account.dca?.sources?.[edit?.id];
    field('code').readOnly = confirming || editingDca || !!linkedRedemption || (!!code && !edit);
    field('amount').readOnly = confirming;
    field('date').readOnly = !!installment;
    field('amount').value = edit?.amount ?? installment?.row.amount ?? '';
    field('qty').readOnly = !!linkedRedemption;
    field('qty').value = (linkedRedemption || edit)?.qty ?? (reminder && finite(reminder.planned_qty) ? reminder.planned_qty : '');
    if (registerRedemption && reminder && finite(reminder.target_fee_rate)) {
      field('redemption_rate').value = reminder.target_fee_rate;
    }
    field('date').min = account.min_date || (buy ? account.start_date || account.trades.at(-1)?.date : account.trades[0]?.date || receipt?.date) || '';
    field('date').max = account.max_date || today;
    field('date').value = edit?.subscription_date || edit?.date || installment?.row.due_date || today;
    originalDay.value = historical ? edit?.original_buy_date || edit?.nav_date || edit?.date || '' : '';
    field('nav').value = edit?.nav ?? '';
    navDay.value = edit?.nav_date || installment?.row.due_date || '';
    navDay.readOnly = !!installment;
    if (edit?.subscription_fee) {
      field('fee_kind').value = edit.subscription_fee.kind;
      field('fee').value = edit.subscription_fee.value;
    }
    const showError = message => { error.textContent = message; error.hidden = false; };
    const navKey = () => `${field('code').value}:${field('nav_date').value}`;
    if (edit?.nav) fetchedNavKey = navKey();

    function draftFeeObject() {
      if (historical) return edit?.subscription_fee || null;
      if (accountFee) return accountFee;
      const kind = field('fee_kind').value;
      if (kind === 'none') return {kind, value: 0};
      const value = Number(field('fee').value);
      if (kind && field('fee').value !== '' && finite(value) && value >= 0) return {kind, value};
      return null;
    }

    function buildDraftPayload() {
      const effectiveSide = registerRedemption ? 'fund_redeem_pending' : pending ? 'fund_pending' : side;
      const payload = {
        side: effectiveSide,
        strategy: owner.value,
        code: field('code').value,
        date: field('date').value,
        qty: field('qty').value === '' ? null : Number(field('qty').value),
        amount: field('amount').value === '' ? null : Number(field('amount').value),
      };
      if (account.trading_accounts && field('trading_account').value) {
        payload.trading_account = field('trading_account').value;
      }
      if (account.trading_accounts && reminder?.trading_account && reminder.trading_account !== 'unlocated') {
        payload._origin_trading_account = reminder.trading_account;
      }
      const origin = linkedRedemption?.trading_account
        || (edit ? (edit.trading_account || 'unlocated') : null)
        || installment?.plan?.trading_account
        || reminder?.trading_account
        || (registerRedemption ? accountHint : '');
      if (origin) payload._origin_trading_account = origin;
      if (linkedRedemption || installment?.plan?.trading_account) payload._locked_custody = true;
      if (linkedRedemption) {
        payload.pending_id = linkedRedemption.id;
        payload._receipt_mode = true;
      }
      if (registerRedemption) {
        payload.nav_date = redemptionNav.value;
        if (field('redemption_rate').value !== '') {
          payload.auto_confirm = true;
          payload.redemption_rate = Number(field('redemption_rate').value);
          payload.expected_cash_date = redemptionNav.value || field('date').value;
        }
      } else if (pending) {
        if (manualNavDay) payload.nav_date = navDay.value;
        if (!accountFee) payload.subscription_fee = draftFeeObject();
      } else if (buy) {
        if (field('nav').value !== '') payload.nav = Number(field('nav').value);
        if (manualNavDay) payload.nav_date = navDay.value;
        if (historical) payload.original_buy_date = originalDay.value;
        if (confirming) {
          payload.subscription_date = field('date').value;
          payload.date = edit.date;
        }
        const fee = draftFeeObject();
        if (fee) payload.subscription_fee = fee;
      }
      return payload;
    }

    function syncFormChrome() {
      if (registerRedemption) {
        redemptionNav.min = field('date').value;
        if (!manualRedemptionNav) redemptionNav.value = field('date').value;
        document.querySelector('#fund-redemption-nav-summary').textContent = `赎回净值日 · ${redemptionNav.value || '随申请日'}（可改）`;
      }
      const kind = field('fee_kind').value;
      const usesFee = pending && !accountFee && (kind === 'rate' || kind === 'fixed');
      document.querySelector('#fund-fee-field').hidden = !usesFee;
      document.querySelector('#fund-fee-label').textContent = kind === 'rate' ? '实际费率 / %' : '申购费 / 元';
      field('fee').disabled = !usesFee || confirming;
      originalDay.max = field('date').value;
      navDay.max = confirming ? edit.date : historical ? field('date').value : '';
    }

    function applyPreview(data) {
      lastPreview = data;
      if (!manualNavDay && (pending || confirming)) navDay.value = data.fund?.nav_date || '';
      const currentCode = field('code').value;
      if (pending && !accountFee && feeCode !== currentCode) {
        feeCode = currentCode;
        const remembered = data.fund?.default_fee;
        if (!edit) {
          field('fee_kind').value = remembered?.kind || '';
          field('fee').value = remembered?.value ?? '';
          syncFormChrome();
        }
      }
      const location = renderCustodySelect(field('trading_account'), data.custody);
      if (installment?.plan?.trading_account) field('trading_account').disabled = true;
      const holding = data.holding || {};
      const held = holding.held || 0;
      const available = holding.available || 0;
      field('qty').max = buy ? '1000000000' : String(linkedRedemption?.qty ?? available);
      const estimate = data.fund?.estimated_qty;
      if (buy && !pending) {
        if (!historical && !manualQty) field('qty').value = estimate || '';
        recalcQty.hidden = historical || !manualQty || !estimate;
      } else {
        recalcQty.hidden = true;
      }
      const feeLabel = data.fund?.fee_label || '待设置费用';
      const shifted = navDay.value && navDay.value !== field('date').value;
      const confirmation = data.fund?.estimated_confirm_date && `T+${data.fund.confirm_lag} ${confirming ? "持有期起算日" : "预计确认日"} ${data.fund.estimated_confirm_date}`;
      summary.textContent = [shifted && `净值日 ${navDay.value}`, confirmation, (accountFee || confirming) && feeLabel].filter(Boolean).join(' · ');
      summary.hidden = !(pending || confirming) || !summary.textContent;
      preview.hidden = confirming;
      preview.textContent = owner.value
        ? `${strategyName(owner.value)}现金 ${money(data.owner_cash)} 元 · ${registerRedemption ? '可申请赎回' : '持有'} ${fundShares(registerRedemption ? available : held)} 份${finite(data.cash_delta) ? ` · 记账后现金 ${money(data.owner_cash_after)} 元` : ''}`
        : '请选择所属策略。';
      if (location?.id) preview.textContent += ' · 账户现金 ' + money(location.cash) + ' 元';

      if (registerRedemption) {
        const navPrice = account.fund_positions?.[currentCode]?.nav;
        const qtyNum = Number(field('qty').value);
        const rateNum = field('redemption_rate').value === '' ? null : Number(field('redemption_rate').value);
        if (finite(qtyNum) && qtyNum > 0 && finite(navPrice) && navPrice > 0) {
          const gross = qtyNum * navPrice;
          preview.textContent += ` · 估值约 ${money(gross)} 元`;
          if (finite(rateNum) && rateNum >= 0 && rateNum < 100) {
            preview.textContent += ` · 扣费后约 ${money(gross * (1 - rateNum / 100))} 元`;
          }
        }
        renderRedemptionDetails(currentCode, available, location?.id || '', navPrice);
      }

      for (const name of ['amount', 'qty']) field(name).setCustomValidity('');
      if (data.validation_error && data.validation_field && field(data.validation_field)) {
        field(data.validation_field).setCustomValidity(data.validation_error);
      }
    }

    function renderRedemptionDetails(currentCode, available, selectedAcc, navPrice) {
      const allLots = (account.fund_lots?.lots || []).filter(item => item.code === currentCode && item.available_qty > 0);
      const ownerLots = owner.value ? allLots.filter(item => item.strategy === owner.value) : allLots;
      const sliceLots = selectedAcc ? ownerLots.filter(item => item.trading_account === selectedAcc) : ownerLots;

      if (!owner.value) {
        const byStrat = new Map();
        for (const item of allLots) {
          byStrat.set(item.strategy, (byStrat.get(item.strategy) || 0) + item.available_qty);
        }
        const summaryParts = [...byStrat.entries()].map(([s, q]) => `${strategyName(s)} ${fundShares(q)} 份`);
        redeemAvail.textContent = summaryParts.length
          ? `当前可赎回分布：${summaryParts.join(' · ')}（请先选择策略）`
          : '请先选择所属策略与交易账户查看可赎份额。';
      } else if (account.trading_accounts && !selectedAcc) {
        const byAcc = new Map();
        for (const item of ownerLots) {
          byAcc.set(item.trading_account, (byAcc.get(item.trading_account) || 0) + item.available_qty);
        }
        const accParts = [...byAcc.entries()].map(([accId, q]) => `${custodyName(account, accId)} ${fundShares(q)} 份`);
        redeemAvail.textContent = accParts.length
          ? `各账户可赎：${accParts.join(' · ')}（请选择交易账户）`
          : '该策略暂无可用份额。';
      } else {
        const valueNote = finite(navPrice) && navPrice > 0 ? `（参考市值约 ${money(available * navPrice)} 元）` : '';
        redeemAvail.textContent = `当前可申请赎回：${fundShares(available)} 份${valueNote}`;
      }

      for (const btn of redeemQuick.querySelectorAll('[data-redeem-ratio]')) {
        btn.disabled = !(available > 0);
        btn.onclick = () => {
          if (!(available > 0)) return;
          const ratioVal = Number(btn.dataset.redeemRatio);
          const next = ratioVal === 1 ? available : Math.floor(available * ratioVal * 1e6) / 1e6;
          field('qty').value = next > 0 ? String(Number(next.toFixed(6))) : '';
          form.oninput();
        };
      }

      const showLots = Boolean(owner.value && (!account.trading_accounts || selectedAcc) && sliceLots.length);
      redeemLotsBox.hidden = !showLots;
      let firstUnready = null;
      let safeQty = 0;
      if (showLots) {
        let cumulative = 0;
        const lotRows = sliceLots.map(lot => {
          cumulative = Number((cumulative + lot.available_qty).toFixed(6));
          if (lot.ready_7d && !firstUnready) safeQty = cumulative;
          if (!lot.ready_7d && !firstUnready) firstUnready = lot;
          const badge = lot.ready_7d
            ? '已满7天'
            : `<span class="reminder-badge is-due">未满7天(${esc(lot.min_7d_sell_date)}达标)</span>`;
          return `<tr><td>${esc(lot.buy_date)}<small>确认 ${esc(lot.confirm_date)}</small></td><td>已持 ${lot.held_days} 天<small>${badge}</small></td><td class="num">${fundShares(lot.available_qty)}<small>累计 ${fundShares(cumulative)}</small></td><td><button type="button" class="text-button" data-pick-redeem-qty="${cumulative}">卖到此批</button></td></tr>`;
        }).join('');
        redeemLotsBox.innerHTML = `<table><thead><tr><th scope="col">买入批次（FIFO）</th><th scope="col">持有期</th><th scope="col" class="num">可用份额</th><th scope="col">操作</th></tr></thead><tbody>${lotRows}</tbody></table>`;
        redeemLotsBox.onclick = event => {
          const btn = event.target.closest('[data-pick-redeem-qty]');
          if (!btn) return;
          field('qty').value = btn.dataset.pickRedeemQty;
          form.oninput();
        };
      }

      const qtyVal = Number(field('qty').value);
      let touchedUnready = null;
      if (showLots && finite(qtyVal) && qtyVal > 0) {
        let rem = qtyVal;
        for (const lot of sliceLots) {
          if (rem <= 0) break;
          if (!lot.ready_7d) {
            touchedUnready = lot;
            break;
          }
          rem = Number((rem - lot.available_qty).toFixed(6));
        }
      } else if (showLots && firstUnready && !field('qty').value) {
        touchedUnready = null;
      }

      if (touchedUnready) {
        redeemFeeWarn.textContent = `按先进先出，本次将触及 ${touchedUnready.buy_date} 买入的批次（当前仅持有 ${touchedUnready.held_days} 天，今天提交确认时计 ${touchedUnready.holding_days_if_sold_now} 天，未满 7 天可能收 1.5% 赎回费；最早 ${touchedUnready.min_7d_sell_date} 满 7 天）。${safeQty > 0 ? `只卖已满 7 天批次可填 ${fundShares(safeQty)} 份。` : ''}`;
        redeemFeeWarn.hidden = false;
        switchRemindBtn.hidden = false;
        switchRemindBtn.onclick = () => {
          dialog.close();
          openSellReminder(account, currentCode, owner.value, {lot: touchedUnready});
        };
      } else {
        redeemFeeWarn.hidden = true;
        switchRemindBtn.hidden = true;
      }
    }

    function requestPreview(immediate = false) {
      clearTimeout(timer);
      const mySeq = ++seq;
      const run = async () => {
        try {
          const data = await accountRequest(API.etf.eventPreview, {
            revision: account.revision,
            event_id: edit?.id || null,
            payload: buildDraftPayload(),
          });
          if (mySeq !== seq || !dialog.open || dialog.dataset.session !== session) return false;
          applyPreview(data);
          return true;
        } catch (failure) {
          if (mySeq === seq && dialog.open && dialog.dataset.session === session) showError(failure.message);
          return false;
        }
      };
      if (immediate) return run();
      timer = setTimeout(run, 80);
      return Promise.resolve();
    }

    form.oninput = event => {
      if (event?.target === field('code')) {
        fillFundName(dialog, session, field('code'), fundName, nameState);
      }
      if (event?.target === field('fee_kind') || event?.target === field('fee')) feeCode = field('code').value;
      if (event?.target === field('qty')) manualQty = !!field('qty').value;
      if (event?.target === redemptionNav) manualRedemptionNav = !!redemptionNav.value && redemptionNav.value !== field('date').value;
      if (event?.target === field('date') && (pending || confirming) && !installment) {
        manualNavDay = false;
        navDay.value = '';
      }
      if (event?.target === navDay) manualNavDay = !!navDay.value;
      if (event?.target === field('nav')) fetchedNavKey = field('nav').value ? navKey() : undefined;
      if (fetchedNavKey && fetchedNavKey !== navKey()) {
        field('nav').value = '';
        fetchedNavKey = undefined;
      }
      requestId = crypto.randomUUID();
      error.hidden = true;
      syncFormChrome();
      requestPreview();
    };
    syncFormChrome();
    requestPreview(true);

    if (!receipt?.auto_confirm && receipt?.nav_date && receipt.redemption_rate != null) {
      const help = document.querySelector('#fund-help');
      const active = () => dialog.open && dialog.dataset.session === session && !saving && !saved;
      const quoteRequestId = requestId;
      help.textContent = '正在查询赎回净值；也可直接填写平台实际到账金额。';
      void accountRequest(API.etf.fundNav, {redemption_id: receipt.id}).then(result => {
        if (!active()) return;
        help.textContent = `净值日 ${result.date} · 赎回费率 ${receipt.redemption_rate}% · 预计回款 ${money(result.estimated_amount)} 元。请按平台实收核对，可修改。`;
        if (requestId === quoteRequestId && !field('amount').value && result.estimated_amount > 0) {
          field('amount').value = result.estimated_amount.toFixed(2);
          form.oninput();
        }
      }).catch(() => {
        if (active()) help.textContent = '暂未取得回款估算，请按平台实际到账金额填写。';
      });
    }

    fetchNav.onclick = async () => {
      const targetCode = field('code').value, targetDate = field('nav_date').value;
      if (!/^\d{6}$/.test(targetCode) || !targetDate) return showError('请先填写六位基金代码和申购净值日期。');
      error.hidden = true;
      fetchNav.disabled = true;
      try {
        const result = await accountRequest(API.etf.fundNav, {code: targetCode, date: targetDate});
        if (!saving && !saved && dialog.open && dialog.dataset.session === session && field('code').value === targetCode && field('nav_date').value === targetDate) {
          field('nav').value = result.nav;
          fetchedNavKey = navKey();
          form.oninput();
        }
      } catch (failure) {
        if (dialog.open && dialog.dataset.session === session) showError(failure.message);
      } finally {
        if (dialog.dataset.session === session) fetchNav.disabled = false;
      }
    };
    recalcQty.onclick = () => {
      manualQty = false;
      form.oninput();
    };
    document.querySelector('#fund-cancel').onclick = () => { if (!saving) dialog.close(); };
    dialog.oncancel = event => { if (saving) event.preventDefault(); };
    form.onsubmit = async event => {
      event.preventDefault();
      if (saving) return;
      clearTimeout(timer);
      if (!saved && !(await requestPreview(true))) return;
      if (!saved && !form.reportValidity()) return;
      if (!saved && pending && (!field('nav_date').value || (!accountFee && !draftFeeObject()))) {
        return showError('请先确认申购日期和费用。');
      }
      if (!saved && buy && field('nav').value && !field('nav_date').value) return showError('请填写单位净值对应的日期。');
      saving = true;
      save.disabled = true;
      fields.disabled = true;
      error.hidden = true;
      try {
        if (!saved) {
          if (confirming && !field('nav').value) {
            options.open = true;
            if (!navDay.value || navDay.value > edit.date) return showError('净值日不能晚于份额确认日。');
            const quote = await accountRequest(API.etf.fundNav, {code: edit.code, date: navDay.value});
            field('nav').value = quote.nav;
            fetchedNavKey = navKey();
          }
          const payload = {
            request_id: requestId,
            revision: account.revision,
            side,
            strategy: owner.value,
            code: field('code').value,
            date: field('date').value,
            qty: Number(field('qty').value),
            amount: Number(field('amount').value),
          };
          if (account.trading_accounts) payload.trading_account = field('trading_account').value;
          if (edit) payload.event_id = edit.id;
          if (registerRedemption) {
            payload.side = 'fund_redeem_pending';
            payload.auto_confirm = true;
            delete payload.amount;
            payload.nav_date = redemptionNav.value;
            if (field('redemption_rate').value !== '') {
              payload.redemption_rate = Number(field('redemption_rate').value);
              payload.expected_cash_date = redemptionNav.value || field('date').value;
            }
            if (reminder?.id) payload.reminder_id = reminder.id;
          }
          if (linkedRedemption) {
            payload.pending_id = linkedRedemption.id;
            delete payload.qty;
          }
          if (pending) {
            payload.side = 'fund_pending';
            payload.nav_date = field('nav_date').value;
            if (!accountFee) payload.subscription_fee = draftFeeObject();
            delete payload.qty;
          } else if (buy) {
            if (historical) payload.original_buy_date = originalDay.value;
            if (confirming) {
              payload.subscription_date = field('date').value;
              payload.date = edit.date;
            }
            if (field('nav').value) payload.nav = Number(field('nav').value);
            if (field('nav_date').value) payload.nav_date = field('nav_date').value;
            const fee = draftFeeObject();
            if (edit?.code === payload.code && fee) payload.subscription_fee = fee;
          }
          if (installment) {
            await accountRequest(API.etf.dcaRecord, {
              ...payload,
              id: installment.plan.id,
              due_date: installment.row.due_date,
              plan_amount: installment.plan.amount,
              plan_account: installment.plan.trading_account ?? null,
            });
          } else {
            await accountRequest(edit ? API.etf.eventEdit : API.etf.event, payload);
          }
          saved = true;
        }
        await reloadAccount();
        dialog.close();
        if (installment) installment.onSaved();
        else showEntryReceipt(edit?.id || requestId, !!edit);
      } catch (failure) {
        showError(saved ? '本笔已保存，可点击刷新账户核对。' : failure.message);
      } finally {
        saving = false;
        fields.disabled = saved;
        save.disabled = false;
        save.textContent = saved ? '刷新账户' : saveLabel;
      }
    };
    dialog.showModal();
    fillFundName(dialog, session, field('code'), fundName, nameState);
  }

  function openDcaPlans(account, strategy = '', code = '', selectedPlanId = '') {
    const dialog = document.querySelector('#dca-dialog');
    const form = document.querySelector('#dca-form');
    const fields = document.querySelector('#dca-fields');
    const save = document.querySelector('#dca-save');
    const error = document.querySelector('#dca-error');
    const plansBox = document.querySelector('#dca-plans');
    const installmentsBox = document.querySelector('#dca-installments');
    const formTitle = document.querySelector('#dca-form-title');
    const fundName = code && fundDisplayName(code);
    document.querySelector('#dca-title').textContent = code
      ? `${strategyName(strategy)} · ${fundName || code}定投计划`
      : '定投计划';
    const nameHint = document.querySelector('#dca-fund-name');
    const frequencySelect = form.elements.namedItem('frequency');
    const anchorSelect = form.elements.namedItem('anchor');
    const anchorLabel = document.querySelector('#dca-anchor-label');
    const codeInput = form.elements.namedItem('code');
    const planOwner = form.elements.namedItem('strategy');
    const plans = (account.dca?.plans || []).filter(plan =>
      !code || (plan.code === code && (plan.strategy || 'core') === strategy));
    let selectedPlan = plans.find(plan => plan.id === selectedPlanId) || (plans.length === 1 ? plans[0] : null);
    const FREQUENCY_ANCHORS = {
      monthly: Array.from({length: 31}, (_, i) => [i + 1, `${i + 1} 日`]),
      weekly: [[1, '周一'], [2, '周二'], [3, '周三'], [4, '周四'], [5, '周五']],
    };
    let editing = null, saving = false;
    const nameState = {};
    const session = crypto.randomUUID();
    dialog.dataset.session = session;
    form.reset(); error.hidden = true; fields.disabled = false; save.disabled = false;
    fields.hidden = save.hidden = Boolean(code && plans.length > 1);
    codeInput.readOnly = Boolean(code);
    codeInput.value = code;
    planOwner.innerHTML = `<option value="">请选择所属组合</option>${strategyOptions(ownerViews().filter(acceptsFunds))}`;
    planOwner.value = strategy;
    planOwner.disabled = Boolean(code);
    nameHint.textContent = fundName || '';
    nameHint.hidden = !fundName;
    save.textContent = '保存计划'; formTitle.textContent = '添加计划';
    const planAccount = form.elements.namedItem('trading_account');
    planAccount.parentElement.hidden = planAccount.disabled = !account.trading_accounts;
    planAccount.replaceChildren(new Option('跟随产品或渠道默认账户', ''), ...Object.entries(account.trading_accounts?.accounts || {})
      .filter(([, r]) => r.channel === 'fund').map(([id, r]) => new Option(r.name, id)));
    function fillAnchors() {
      const current = Number(anchorSelect.value);
      const anchors = FREQUENCY_ANCHORS[frequencySelect.value] || [];
      anchorLabel.hidden = anchorSelect.disabled = anchors.length === 0;
      anchorSelect.innerHTML = anchors.map(([value, label]) => `<option value="${value}">${label}</option>`).join('');
      if ([...anchorSelect.options].some(option => Number(option.value) === current)) anchorSelect.value = current;
    }
    function editPlan(plan) {
      editing = plan;
      fields.hidden = save.hidden = false;
      planOwner.value = plan.strategy || 'core';
      planAccount.value = plan.trading_account || '';
      formTitle.textContent = '修改计划';
      save.textContent = '保存修改';
      codeInput.value = plan.code;
      form.elements.namedItem('amount').value = plan.amount;
      frequencySelect.value = plan.frequency;
      fillAnchors();
      if (!anchorSelect.disabled) anchorSelect.value = plan.anchor;
      form.elements.namedItem('note').value = plan.note || '';
      nameState.code = plan.code;
      nameHint.textContent = fundDisplayName(plan.code) || '';
      nameHint.hidden = !nameHint.textContent;
      error.hidden = true;
    }
    function renderPlans() {
      plansBox.innerHTML = plans.length ? `<table><thead><tr><th scope="col">基金</th><th scope="col">计划</th><th scope="col">状态</th><th scope="col">下次扣款日</th><th scope="col">操作</th></tr></thead><tbody>${plans.map(plan => {
        const name = fundDisplayName(plan.code);
        const ownerLabel = strategyName(plan.strategy || 'core');
        let cadence = '每个交易日';
        if (plan.frequency === 'monthly') cadence = `每月 ${plan.anchor} 日`;
        if (plan.frequency === 'weekly') cadence = `每周${FREQUENCY_ANCHORS.weekly[plan.anchor - 1][1].slice(1)}`;
        const detail = [name && plan.code, !code && ownerLabel].filter(Boolean).join(' · ');
        return `<tr><td>${esc(name || plan.code)}${detail ? `<small>${esc(detail)}</small>` : ''}</td><td>${cadence} · ${money(plan.amount)} 元${account.trading_accounts ? `<small>${plan.trading_account ? esc(custodyName(account, plan.trading_account)) : '跟随默认账户'}</small>` : ''}${plan.note ? `<small>${esc(plan.note)}</small>` : ''}</td><td>${plan.enabled ? '启用中' : '已停用'}</td><td>${plan.next_due ? esc(plan.next_due) : '—'}</td><td><div class="pending-fund-actions"><button type="button" class="text-button" aria-controls="dca-installments" aria-expanded="${selectedPlan === plan}" data-dca-history="${esc(plan.id)}">每期记录</button><button type="button" class="text-button" data-dca-edit="${esc(plan.id)}">修改</button><button type="button" class="text-button" data-dca-toggle="${esc(plan.id)}">${plan.enabled ? '停用' : '启用'}</button><button type="button" class="text-button" data-dca-delete="${esc(plan.id)}">删除计划</button></div></td></tr>`;
      }).join('')}</tbody></table>` : '<div class="empty">暂无定投计划。请在基金 App 设定自动扣款后，把计划录到这里。</div>';
      plansBox.querySelectorAll('[data-dca-edit]').forEach(button => button.onclick = () => {
        const plan = plans.find(row => row.id === button.dataset.dcaEdit);
        if (plan) editPlan(plan);
      });
      plansBox.querySelectorAll('[data-dca-toggle]').forEach(button => button.onclick = () => {
        const plan = plans.find(row => row.id === button.dataset.dcaToggle);
        if (!plan) return;
        changePlan(API.etf.dcaSave, {...plan, enabled: !plan.enabled},
          plan.enabled ? '定投计划已停用' : '定投计划已启用', {keepOpen: true});
      });
      plansBox.querySelectorAll('[data-dca-delete]').forEach(button => button.onclick = () => {
        if (window.confirm('删除这个定投计划？删除后将无法从定投管理查看或补记该计划的期次。已有申购仍保留在流水里。')) {
          changePlan(API.etf.dcaDelete, {id: button.dataset.dcaDelete}, '定投计划已删除', {keepOpen: true});
        }
      });
      const historyButtons = [...plansBox.querySelectorAll('[data-dca-history]')];
      for (const button of historyButtons) {
        button.onclick = () => {
          const plan = plans.find(row => row.id === button.dataset.dcaHistory);
          selectedPlan = selectedPlan === plan ? null : plan;
          for (const item of historyButtons) item.setAttribute('aria-expanded', String(item.dataset.dcaHistory === selectedPlan?.id));
          renderInstallments();
        };
      }
    }
    let installmentSort = {key: 'date', dir: -1};
    function renderInstallments() {
      installmentsBox.hidden = !selectedPlan;
      if (!selectedPlan) return;
      const plan = selectedPlan;
      const statuses = {missing: '未记账', pending: '待确认份额', confirmed: '已确认', voided: '已撤销登记', deleted: '已删除'};
      const installments = plan.installments || [];
      const rows = sortRows(installments, installmentSort, (row, key) => key === 'date' ? row.due_date : row.amount).map(row => {
        const status = statuses[row.status];
        const action = row.restoration_terms ? '重新补记' : row.status === 'missing' ? '手动补记' : '';
        const detail = [row.code !== plan.code ? row.code : '', dcaSourceLabel(row.source),
          row.date && row.date !== row.due_date ? `记账 ${row.date}` : '',
          row.possible_manual ? '有手动申购待核对' : '', row.reason].filter(Boolean).join(' · ');
        return `<tr><td>${esc(row.due_date)}</td><td class="num">${money(row.amount)}</td><td>${esc(status)}${detail ? `<small>${esc(detail)}</small>` : ''}</td><td>${row.order_id ? `<button type="button" class="text-button" data-dca-order="${esc(row.order_id)}">订单</button> ` : ''}${action ? `<button type="button" class="text-button" data-dca-due="${esc(row.due_date)}">${action}</button>` : ''}</td></tr>`;
      }).join('');
      installmentsBox.innerHTML = `<div class="section-heading"><h3 id="dca-installments-title">${esc(fundDisplayName(plan.code) || plan.code)} · 每期记录</h3><span class="subtle">最近 ${esc(account.dca.history_days)} 天</span></div>
        ${rows ? `<div class="table-wrap dca-history-table"><table><thead><tr>${sortTh('扣款日', 'date', installmentSort)}${sortTh('金额 / 元', 'amount', installmentSort, true)}<th scope="col">记账状态</th><th scope="col">操作</th></tr></thead><tbody>${rows}</tbody></table></div>` : '<p class="subtle">这段时间暂无到期记录。</p>'}`;
      installmentsBox.onclick = event => {
        const button = event.target.closest('[data-sort-key]');
        if (!button) return;
        installmentSort = nextSort(installmentSort, button.dataset.sortKey, button.closest('th').classList.contains('num'));
        renderInstallments();
        installmentsBox.querySelector(`[data-sort-key="${installmentSort.key}"]`).focus();
      };
      for (const button of installmentsBox.querySelectorAll('[data-dca-order]')) {
        button.onclick = () => {
          openFundOrders(button.dataset.dcaOrder);
          document.querySelector('#fund-orders-dialog').addEventListener('close', () => {
            if (dialog.open) openDcaPlans(currentAccount(), strategy, code, plan.id);
          }, {once: true});
        };
      }
      for (const button of installmentsBox.querySelectorAll('[data-dca-due]')) {
        button.onclick = () => {
          if (saving) return;
          const row = plan.installments.find(item => item.due_date === button.dataset.dcaDue);
          const terms = {...plan, ...row.restoration_terms};
          openFundTrade(account, 'fund_pending', terms.code, terms.strategy || 'core', null, null, {
            plan: terms, row,
            onSaved: () => {
              openDcaPlans(currentAccount(), strategy, code, plan.id);
              document.querySelector('#status').textContent = '定投已补记';
            },
          });
        };
      }
    }
    frequencySelect.onchange = fillAnchors;
    form.elements.namedItem('code').oninput = event => fillFundName(dialog, session, event.target, nameHint, nameState);
    document.querySelector('#dca-cancel').onclick = () => { if (!saving) dialog.close(); };
    dialog.oncancel = event => { if (saving) event.preventDefault(); };
    async function changePlan(path, payload, message, {keepOpen = false} = {}) {
      if (saving) return;
      saving = true; save.disabled = true; fields.disabled = true; error.hidden = true;
      try {
        await accountRequest(path, payload);
      } catch (failure) {
        error.textContent = failure.message; error.hidden = false;
        saving = false; fields.disabled = false; save.disabled = false;
        return;
      }
      if (!keepOpen) dialog.close();
      try {
        await reloadAccount();
        if (keepOpen) openDcaPlans(currentAccount(), strategy, code, selectedPlan?.id);
        document.querySelector('#status').textContent = message;
      } catch {
        dialog.close();
        document.querySelector('#status').textContent = `${message}，请刷新页面核对。`;
      }
    }
    form.onsubmit = event => {
      event.preventDefault();
      if (saving || save.hidden || !form.reportValidity()) return;
      const payload = {
        code: codeInput.value.trim(),
        strategy: planOwner.value,
        amount: Number(form.elements.namedItem('amount').value),
        frequency: frequencySelect.value,
        note: form.elements.namedItem('note').value.trim(),
        enabled: editing?.enabled ?? true,
      };
      if (!anchorSelect.disabled) payload.anchor = Number(anchorSelect.value);
      if (editing) payload.id = editing.id;
      if (account.trading_accounts) payload.trading_account = planAccount.value;
      changePlan(API.etf.dcaSave, payload, editing ? '定投计划已保存' : '定投计划已添加');
    };
    fillAnchors();
    renderPlans();
    renderInstallments();
    if (code && plans.length === 1) editPlan(plans[0]);
    if (!dialog.open) dialog.showModal();
  }

  function openSellReminder(account, code, strategy = '', {lot = null, reminder = null} = {}) {
    const dialog = document.querySelector('#sell-reminder-dialog');
    const form = document.querySelector('#sell-reminder-form');
    const fields = document.querySelector('#sell-reminder-fields');
    const save = document.querySelector('#sell-reminder-save');
    const error = document.querySelector('#sell-reminder-error');
    const lotsBox = document.querySelector('#sell-reminder-lots');
    const preview = document.querySelector('#sell-reminder-preview');
    const chips = document.querySelector('#sell-reminder-day-chips');
    const field = name => form.elements.namedItem(name);
    const today = shanghaiToday();
    const session = crypto.randomUUID();
    dialog.dataset.session = session;
    form.reset();
    fields.disabled = false;
    save.disabled = false;
    error.hidden = true;
    save.textContent = reminder ? '保存修改' : '保存预约';

    const targetCode = reminder?.code || code;
    const fundName = fundDisplayName(targetCode);
    document.querySelector('#sell-reminder-title').textContent = reminder ? '修改预约卖出' : '预约卖出';
    document.querySelector('#sell-reminder-help').textContent = `${fundName ? `${fundName}（${targetCode}）` : targetCode} · 按买入确认日与交易日历推算最早可卖日；到期前一天 18:30 在收盘报告中预告，可随时手动调整日期。`;

    const allLots = (account.fund_lots?.lots || []).filter(item =>
      item.code === targetCode && (!strategy || item.strategy === strategy));
    let selectedLot = lot || (reminder?.lot_id && allLots.find(item => item.lot_id === reminder.lot_id))
      || (allLots.length ? allLots[allLots.length - 1] : null);
    let selectedLotId = reminder ? (reminder.lot_id || null) : (selectedLot?.lot_id || null);

    const fundOwners = ownerViews().filter(acceptsFunds);
    const holders = fundOwners.filter(row => account.strategy_fund_positions?.[row.id]?.[targetCode]?.qty > 0);
    const ownerSelect = field('strategy');
    const chosenStrategy = reminder?.strategy || strategy || selectedLot?.strategy || (holders[0]?.id || 'core');
    const choices = strategy ? fundOwners.filter(row => row.id === strategy) : (holders.length ? holders : fundOwners);
    ownerSelect.innerHTML = `<option value="">请选择策略</option>${strategyOptions(choices)}`;
    ownerSelect.value = chosenStrategy;
    ownerSelect.disabled = Boolean(strategy || reminder);

    const accountSelect = field('trading_account');
    const fundAccounts = Object.entries(account.trading_accounts?.accounts || {}).filter(([, row]) => row.channel === 'fund');
    accountSelect.parentElement.hidden = accountSelect.disabled = !fundAccounts.length;
    accountSelect.replaceChildren(
      new Option('不限账户', ''),
      ...fundAccounts.map(([id, row]) => new Option(row.name, id)),
    );
    const initAcc = reminder?.trading_account || selectedLot?.trading_account || '';
    accountSelect.value = initAcc === 'unlocated' ? '' : initAcc;

    field('buy_date').max = today;
    field('buy_date').value = reminder?.buy_date || selectedLot?.buy_date || today;
    field('confirm_lag').value = String(reminder?.confirm_lag || selectedLot?.confirm_lag || account.fund_confirm_lags?.[targetCode] || 1);
    field('target_days').value = String(reminder?.target_days ?? 7);
    field('remind_date').value = reminder?.remind_date || '';
    field('advance_days').value = String(reminder?.advance_days ?? 0);
    field('planned_scope').value = reminder?.planned_scope || (selectedLot ? 'lot' : 'all');
    field('planned_qty').value = reminder?.planned_qty ?? (selectedLot ? (selectedLot.available_qty || selectedLot.qty) : '');
    field('target_fee_rate').value = reminder?.target_fee_rate ?? '';
    field('note').value = reminder?.note || '';

    let manualRemind = Boolean(reminder);
    let seq = 0, timer;
    let saving = false;

    function syncChips() {
      const days = Number(field('target_days').value);
      for (const btn of chips.querySelectorAll('[data-target-days]')) {
        btn.classList.toggle('is-active', Number(btn.dataset.targetDays) === days);
      }
    }

    function syncScopeField() {
      const scope = field('planned_scope').value;
      const qtyField = document.querySelector('#sell-reminder-qty-field');
      qtyField.hidden = scope === 'all';
      field('planned_qty').disabled = scope === 'all';
      field('planned_qty').required = scope === 'custom';
    }

    function renderLots() {
      lotsBox.hidden = !allLots.length;
      if (!allLots.length) return;
      lotsBox.innerHTML = `<table><thead><tr><th scope="col">申购批次 / 买入日</th><th scope="col" class="num">已持有</th><th scope="col" class="num">可用份额</th><th scope="col">操作</th></tr></thead><tbody>${allLots.map(row => {
        const active = selectedLotId && row.lot_id === selectedLotId;
        const accLabel = account.trading_accounts ? custodyName(account, row.trading_account) : '';
        return `<tr class="${active ? 'sell-lot-selected' : ''}"><td>${esc(row.buy_date)}<small>确认 ${esc(row.confirm_date)}${accLabel ? ` · ${esc(accLabel)}` : ''}</small></td><td class="num">${row.held_days} 天<small>${row.ready_7d ? '已满7天' : `${row.min_7d_sell_date} 满7天`}</small></td><td class="num">${fundShares(row.available_qty)}</td><td><button type="button" class="text-button" data-lot-pick="${esc(row.lot_id)}">${active ? '已选' : '选择'}</button><button type="button" class="text-button" data-lot-edit="${esc(row.event_id)}">改买入日</button></td></tr>`;
      }).join('')}</tbody></table>`;
    }

    async function refreshProjection(forceFillDate = false) {
      const buyDate = field('buy_date').value;
      const targetDays = Number(field('target_days').value);
      const confirmLag = Number(field('confirm_lag').value || 1);
      if (!buyDate || !Number.isInteger(targetDays) || targetDays < 0 || targetDays > 3650) {
        preview.textContent = '请填写有效的买入日期与目标持有天数（0~3650）。';
        return;
      }
      const mySeq = ++seq;
      try {
        const result = await accountRequest(API.etf.fundSellDatePreview, {
          buy_date: buyDate,
          target_days: targetDays,
          confirm_lag: confirmLag,
        });
        if (mySeq !== seq || !dialog.open || dialog.dataset.session !== session) return;
        if (forceFillDate || !manualRemind || !field('remind_date').value) {
          field('remind_date').value = result.sell_date;
        }
        const statusNote = result.ready_now
          ? `当前已达标（若今日/最近交易日卖出，确认时满 ${result.holding_days_if_sold_now} 天）`
          : `距可卖日还有 ${result.days_until_sell} 天`;
        const fallbackNote = result.calendar_fallback ? ' · 未公布日历区间按周一~周五估算' : '';
        preview.textContent = `确认日 ${result.confirm_date} · 满 ${result.target_days} 天最早可卖 ${result.sell_date}（15:00 前提交 → ${result.redeem_confirm_date} 确认，计 ${result.holding_days_on_sell} 天）· ${statusNote}${fallbackNote}`;
      } catch (failure) {
        if (mySeq === seq && dialog.open && dialog.dataset.session === session) {
          preview.textContent = failure.message;
        }
      }
    }

    lotsBox.onclick = async event => {
      const pick = event.target.closest('[data-lot-pick]');
      if (pick) {
        const chosen = allLots.find(item => item.lot_id === pick.dataset.lotPick);
        if (!chosen) return;
        selectedLot = chosen;
        selectedLotId = chosen.lot_id;
        ownerSelect.value = chosen.strategy;
        if (fundAccounts.length) accountSelect.value = chosen.trading_account === 'unlocated' ? '' : chosen.trading_account;
        field('buy_date').value = chosen.buy_date;
        field('confirm_lag').value = String(chosen.confirm_lag || 1);
        field('planned_scope').value = 'lot';
        field('planned_qty').value = chosen.available_qty || chosen.qty;
        manualRemind = false;
        syncScopeField();
        renderLots();
        refreshProjection(true);
        return;
      }
      const editBtn = event.target.closest('[data-lot-edit]');
      if (editBtn) {
        editBtn.disabled = true;
        error.hidden = true;
        try {
          const context = await accountRequest(API.etf.eventContext, {
            revision: account.revision,
            event_id: editBtn.dataset.lotEdit,
          });
          dialog.close();
          openFundTrade({...account, ...context}, context.event.side, context.event.code, context.event.strategy || 'core', context.event);
        } catch (failure) {
          error.textContent = failure.message;
          error.hidden = false;
        } finally {
          editBtn.disabled = false;
        }
      }
    };

    chips.onclick = event => {
      const btn = event.target.closest('[data-target-days]');
      if (!btn) return;
      field('target_days').value = btn.dataset.targetDays;
      if (Number(btn.dataset.targetDays) === 7 && field('target_fee_rate').value === '') {
        field('target_fee_rate').value = '0';
      }
      manualRemind = false;
      syncChips();
      refreshProjection(true);
    };

    form.oninput = event => {
      error.hidden = true;
      if (event?.target === field('remind_date')) {
        manualRemind = Boolean(field('remind_date').value);
        return;
      }
      if (event?.target === field('planned_scope')) {
        syncScopeField();
        return;
      }
      if (event?.target === field('buy_date') || event?.target === field('target_days') || event?.target === field('confirm_lag')) {
        manualRemind = false;
        syncChips();
        clearTimeout(timer);
        timer = setTimeout(() => refreshProjection(true), 80);
      }
    };

    document.querySelector('#sell-reminder-cancel').onclick = () => { if (!saving) dialog.close(); };
    dialog.oncancel = event => { if (saving) event.preventDefault(); };

    form.onsubmit = async event => {
      event.preventDefault();
      if (saving || !form.reportValidity()) return;
      saving = true;
      save.disabled = true;
      fields.disabled = true;
      error.hidden = true;
      try {
        const scope = field('planned_scope').value;
        const payload = {
          code: targetCode,
          strategy: ownerSelect.value,
          buy_date: field('buy_date').value,
          confirm_lag: Number(field('confirm_lag').value || 1),
          target_days: Number(field('target_days').value),
          remind_date: field('remind_date').value,
          advance_days: Number(field('advance_days').value || 0),
          planned_scope: scope,
          note: field('note').value.trim(),
        };
        if (reminder?.id) payload.id = reminder.id;
        if (selectedLotId) payload.lot_id = selectedLotId;
        if (fundAccounts.length && accountSelect.value) payload.trading_account = accountSelect.value;
        if (scope !== 'all' && field('planned_qty').value !== '') {
          payload.planned_qty = Number(field('planned_qty').value);
        }
        if (field('target_fee_rate').value !== '') {
          payload.target_fee_rate = Number(field('target_fee_rate').value);
        }
        await accountRequest(API.etf.sellRemindersSave, payload);
        await reloadAccount();
        dialog.close();
        document.querySelector('#status').textContent = `${fundName || targetCode} · 已保存预约卖出提醒（${payload.remind_date}）`;
      } catch (failure) {
        error.textContent = failure.message;
        error.hidden = false;
      } finally {
        saving = false;
        save.disabled = false;
        fields.disabled = false;
      }
    };

    syncChips();
    syncScopeField();
    renderLots();
    refreshProjection(!reminder);
    dialog.showModal();
  }

  return { pendingFundSection, openFundVoid, openFundTrade, openRedemptionSchedule, openDcaPlans, openSellReminder };
}
