import { esc, finite, accountRequest } from './ui-core.js';
import { API } from './endpoints.js';
import { fundShares, shanghaiToday, acceptsFunds } from './dashboard-format.js';
import { custodyName } from './trading-accounts.js';
import { createDialogSession } from './draft-dialog.js';

export function createSellReminderDialog({ownerViews, strategyOptions, fundDisplayName, reloadAccount, openFundTrade}) {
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
    const session = createDialogSession(dialog);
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
      return session.runPreview(async isStale => {
        try {
          const result = await accountRequest(API.etf.fundSellDatePreview, {
            buy_date: buyDate,
            target_days: targetDays,
            confirm_lag: confirmLag,
          });
          if (isStale()) return;
          if (forceFillDate || !manualRemind || !field('remind_date').value) {
            field('remind_date').value = result.sell_date;
          }
          const statusNote = result.ready_now
            ? `当前已达标（若今日/最近交易日卖出，确认时满 ${result.holding_days_if_sold_now} 天）`
            : `距可卖日还有 ${result.days_until_sell} 天`;
          const fallbackNote = result.calendar_fallback ? ' · 未公布日历区间按周一~周五估算' : '';
          preview.textContent = `确认日 ${result.confirm_date} · 满 ${result.target_days} 天最早可卖 ${result.sell_date}（15:00 前提交 → ${result.redeem_confirm_date} 确认，计 ${result.holding_days_on_sell} 天）· ${statusNote}${fallbackNote}`;
        } catch (failure) {
          if (!isStale()) {
            preview.textContent = failure.message;
          }
        }
      }, {immediate: true});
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
        session.schedulePreview(() => refreshProjection(true));
      }
    };

    document.querySelector('#sell-reminder-cancel').onclick = () => session.close();

    form.onsubmit = async event => {
      event.preventDefault();
      if (session.saving || !form.reportValidity()) return;
      session.saving = true;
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
        session.saving = false;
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

  return openSellReminder;
}
