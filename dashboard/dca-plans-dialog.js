import { esc, accountRequest, sortTh, nextSort, sortRows } from './ui-core.js';
import { API } from './endpoints.js';
import { money, acceptsFunds, dcaSourceLabel } from './dashboard-format.js';
import { custodyName } from './trading-accounts.js';
import { createDialogSession, fillFundName } from './draft-dialog.js';

export function createDcaPlansDialog({
  currentAccount, ownerViews, strategyOptions, strategyName, fundDisplayName, reloadAccount, openFundTrade, openFundOrders,
}) {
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
    let editing = null;
    const nameState = {};
    const session = createDialogSession(dialog);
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
      form.elements.namedItem('market').value = plan.market || '';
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
        const MARKET_LABELS = {cn: 'A股', us: '美股', eu: '欧股'};
        let cadence = '每个交易日';
        if (plan.frequency === 'monthly') cadence = `每月 ${plan.anchor} 日`;
        if (plan.frequency === 'weekly') cadence = `每周${FREQUENCY_ANCHORS.weekly[plan.anchor - 1][1].slice(1)}`;
        const marketNote = plan.effective_market && plan.effective_market !== 'cn' ? ` · ${MARKET_LABELS[plan.effective_market] || plan.effective_market}休市跳过` : '';
        const detail = [name && plan.code, !code && ownerLabel].filter(Boolean).join(' · ');
        return `<tr><td>${esc(name || plan.code)}${detail ? `<small>${esc(detail)}</small>` : ''}</td><td>${cadence}${esc(marketNote)} · ${money(plan.amount)} 元${account.trading_accounts ? `<small>${plan.trading_account ? esc(custodyName(account, plan.trading_account)) : '跟随默认账户'}</small>` : ''}${plan.note ? `<small>${esc(plan.note)}</small>` : ''}</td><td>${plan.enabled ? '启用中' : '已停用'}</td><td>${plan.next_due ? esc(plan.next_due) : '—'}</td><td><div class="pending-fund-actions"><button type="button" class="text-button" aria-controls="dca-installments" aria-expanded="${selectedPlan === plan}" data-dca-history="${esc(plan.id)}">每期记录</button><button type="button" class="text-button" data-dca-edit="${esc(plan.id)}">修改</button><button type="button" class="text-button" data-dca-toggle="${esc(plan.id)}">${plan.enabled ? '停用' : '启用'}</button><button type="button" class="text-button" data-dca-delete="${esc(plan.id)}">删除计划</button></div></td></tr>`;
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
          if (session.saving) return;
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
    form.elements.namedItem('code').oninput = event => fillFundName(session, event.target, nameHint, nameState, fundDisplayName);
    document.querySelector('#dca-cancel').onclick = () => session.close();
    async function changePlan(path, payload, message, {keepOpen = false} = {}) {
      if (session.saving) return;
      session.saving = true; save.disabled = true; fields.disabled = true; error.hidden = true;
      try {
        await accountRequest(path, payload);
      } catch (failure) {
        error.textContent = failure.message; error.hidden = false;
        session.saving = false; fields.disabled = false; save.disabled = false;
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
      if (session.saving || save.hidden || !form.reportValidity()) return;
      const payload = {
        code: codeInput.value.trim(),
        strategy: planOwner.value,
        amount: Number(form.elements.namedItem('amount').value),
        frequency: frequencySelect.value,
        market: form.elements.namedItem('market').value,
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

  return openDcaPlans;
}
