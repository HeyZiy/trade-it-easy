import { finite, accountRequest } from './ui-core.js';

import { API } from './endpoints.js';

import { money, shanghaiToday, fundShares } from './dashboard-format.js';

function custodyName(account, id) {
  return account.trading_accounts?.accounts[id]?.name || '待归属';
}

function renderCustodySelect(select, custody) {
  const visible = Boolean(custody?.visible);
  select.parentElement.hidden = !visible;
  select.disabled = !visible;
  if (!visible) return null;
  const options = custody.options || [];
  const opts = options.map(opt => new Option(opt.name, opt.id));
  select.replaceChildren(...opts);
  if (!custody.selected && options.length !== 1) {
    select.prepend(new Option('请选择交易账户', ''));
  }
  select.value = custody.selected || '';
  select.disabled = Boolean(custody.locked);
  return {
    id: custody.selected || '',
    qty: custody.selected_qty || 0,
    cash: custody.selected_cash || 0,
  };
}

export { custodyName, renderCustodySelect };

export function createCustodyDialogs({strategyName, reloadAccount, showEntryReceipt}) {
  function openCashAdjust(account, id, edit = null) {
    const dialog = document.querySelector('#adjust-dialog');
    const form = dialog.querySelector('form');
    const field = name => form.elements.namedItem(name);
    const error = form.querySelector('[role=alert]');
    const preview = document.querySelector('#adjust-difference');
    const recorded = account.custody_cash[id] || 0;
    form.reset();
    error.hidden = true;
    if (edit) field('actual').value = (recorded + edit.amount).toFixed(2);
    document.querySelector('#adjust-source').textContent = `${custodyName(account, id)} · 账面现金 ${money(recorded)} 元`;
    Object.assign(field('date'), {
      min: account.min_date || account.trades[0]?.date || account.start_date || '',
      max: account.max_date || shanghaiToday(),
      value: edit?.date || shanghaiToday(),
    });
    let seq = 0, timer;
    const applyPreview = data => {
      const diff = data.cash_adjust?.difference;
      const validNum = finite(diff);
      preview.hidden = !field('actual').value || !validNum;
      preview.textContent = !validNum ? ''
        : diff === 0 ? '与账面一致，无需校准。'
        : `账面将${diff > 0 ? '增加' : '减少'} ${money(Math.abs(diff))} 元，按各策略现金占比分摊，计入收益而非出入金。`;
      preview.classList.toggle('invalid', Boolean(data.validation_error));
      field('amount').value = validNum ? String(diff) : '';
      field('actual').setCustomValidity(data.validation_error || '');
    };
    const refreshPreview = async () => {
      const mySeq = ++seq;
      const raw = field('actual').value;
      if (!raw || !finite(Number(raw))) {
        preview.hidden = true;
        preview.textContent = '';
        field('amount').value = '';
        field('actual').setCustomValidity('');
        return;
      }
      try {
        const data = await accountRequest(API.etf.eventPreview, {
          revision: account.revision,
          event_id: edit?.id || null,
          actual_cash: Number(raw),
          payload: {side: 'cash_adjust', trading_account: id, date: field('date').value},
        });
        if (mySeq === seq && dialog.open) applyPreview(data);
      } catch (failure) {
        if (mySeq === seq && dialog.open) {
          error.textContent = failure.message;
          error.hidden = false;
        }
      }
    };
    const submit = form.querySelector('[type=submit]');
    const fields = form.querySelector('fieldset');
    fields.disabled = submit.disabled = false;
    let requestId = crypto.randomUUID(), saved = false;
    form.oninput = () => {
      requestId = crypto.randomUUID();
      error.hidden = true;
      clearTimeout(timer);
      timer = setTimeout(refreshPreview, 80);
    };
    field('cancel').onclick = () => { if (!submit.disabled) dialog.close(); };
    dialog.oncancel = e => { if (submit.disabled) e.preventDefault(); };
    form.onsubmit = async e => {
      e.preventDefault();
      if (submit.disabled) return;
      clearTimeout(timer);
      await refreshPreview();
      if (!form.reportValidity()) return;
      const payload = {
        side: 'cash_adjust',
        trading_account: id,
        amount: Number(field('amount').value),
        date: field('date').value,
        request_id: requestId,
        revision: account.revision,
      };
      if (edit) payload.event_id = edit.id;
      fields.disabled = submit.disabled = true;
      try {
        if (!saved) {
          await accountRequest(edit ? API.etf.eventEdit : API.etf.event, payload);
          saved = true;
        }
        await reloadAccount();
        dialog.close();
        showEntryReceipt(edit?.id || requestId, !!edit);
      } catch (failure) {
        error.textContent = saved ? '校准已保存，请刷新账户。' : failure.message;
        error.hidden = false;
      } finally {
        fields.disabled = saved;
        submit.disabled = false;
      }
    };
    refreshPreview();
    dialog.showModal();
  }

  function openCustodyMove(account, id, row, edit = null) {
    const dialog = document.querySelector('#custody-dialog');
    const form = dialog.querySelector('form');
    const field = name => form.elements.namedItem(name);
    const error = form.querySelector('[role=alert]');
    const cash = !row;
    const max = cash ? account.custody_cash[id] : row.qty;
    const step = cash ? '0.01' : row.kind === 'fund' ? '0.000001' : '1';
    const target = field('target');
    form.reset();
    error.hidden = true;
    target.replaceChildren();
    document.querySelector('#custody-source').textContent = custodyName(account, id) + ' · ' + (
      cash ? '可划转现金 ' + money(max) + ' 元' : row.code + ' · ' + strategyName(row.strategy) + ' · 可划转 ' + fundShares(max) + ' 份'
    );
    document.querySelector('#custody-unit').textContent = cash ? '划转金额 / 元' : '划转份额';
    Object.assign(field('quantity'), {min: step, step, max: String(max), value: String(edit?.qty ?? edit?.amount ?? max)});
    Object.assign(field('date'), {
      min: account.min_date || account.trades[0]?.date || account.start_date || '',
      max: account.max_date || shanghaiToday(),
      value: edit?.date || shanghaiToday(),
    });
    const submit = form.querySelector('[type=submit]');
    const fields = form.querySelector('fieldset');
    fields.disabled = submit.disabled = false;
    let requestId = crypto.randomUUID(), saved = false;
    accountRequest(API.etf.eventPreview, {
      revision: account.revision,
      event_id: edit?.id || null,
      payload: {
        side: 'custody_transfer',
        kind: row?.kind || 'cash',
        trading_account: id,
        strategy: row?.strategy || '',
        code: row?.code || '',
      },
    }).then(data => {
      if (!dialog.open) return;
      target.replaceChildren(...(data.custody?.target_options || []).map(opt => new Option(opt.name, opt.id)));
      if (edit?.to_account) target.value = edit.to_account;
    }).catch(failure => {
      if (dialog.open) { error.textContent = failure.message; error.hidden = false; }
    });
    form.oninput = () => { requestId = crypto.randomUUID(); error.hidden = true; };
    field('cancel').onclick = () => { if (!submit.disabled) dialog.close(); };
    dialog.oncancel = e => { if (submit.disabled) e.preventDefault(); };
    form.onsubmit = async e => {
      e.preventDefault();
      if (submit.disabled) return;
      const payload = {
        side: 'custody_transfer',
        kind: row?.kind || 'cash',
        trading_account: id,
        to_account: target.value,
        date: field('date').value,
        request_id: requestId,
        revision: account.revision,
      };
      if (row) Object.assign(payload, {strategy: row.strategy, code: row.code, qty: Number(field('quantity').value)});
      else payload.amount = Number(field('quantity').value);
      if (edit) payload.event_id = edit.id;
      fields.disabled = submit.disabled = true;
      try {
        if (!saved) {
          await accountRequest(edit ? API.etf.eventEdit : API.etf.event, payload);
          saved = true;
        }
        await reloadAccount();
        dialog.close();
      } catch (failure) {
        error.textContent = saved ? '划转已保存，请刷新账户。' : failure.message;
        error.hidden = false;
      } finally {
        fields.disabled = saved;
        submit.disabled = false;
      }
    };
    dialog.showModal();
  }

  return { openCashAdjust, openCustodyMove };
}
