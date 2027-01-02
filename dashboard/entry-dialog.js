import { esc, finite, accountRequest } from './ui-core.js';

import { API } from './endpoints.js';

import { number, money, fundShares, acceptsFunds, shanghaiToday } from './dashboard-format.js';

import { renderCustodySelect } from './trading-accounts.js';
import { createDialogSession } from './draft-dialog.js';

export function createEntryDialog({
  ownerViews, strategyOptions, strategyName,
  currentAccount, reloadAccount, showEntryReceipt,
}) {
  return function openEntry(account, suggestion, strategy = 'holding_area', options = {}) {
    const dialog = document.querySelector('#event-dialog');
    const form = document.querySelector('#event-form');
    const error = document.querySelector('#event-error');
    const save = document.querySelector('#event-save');
    const next = document.querySelector('#event-continue');
    const fields = document.querySelector('#event-fields');
    const refresh = document.querySelector('#event-refresh');
    const success = document.querySelector('#event-success');
    const reference = document.querySelector('#entry-reference');
    const armedNote = document.querySelector('#entry-armed-note');
    let confirmationReason = '';
    let confirmedSubmitter = null;
    let lastPreview = null;
    const referenceQty = options.edit ? null : suggestion?.qty;

    for (const option of form.elements.namedItem('side').options) option.disabled = false;
    form.reset(); error.hidden = true; save.disabled = false; next.disabled = false;
    next.hidden = !!options.edit;
    save.textContent = options.edit ? '保存修改' : '保存记账';
    fields.disabled = false; refresh.hidden = true;
    success.hidden = !options.success; success.textContent = options.success || '';
    const session = createDialogSession(dialog);
    const field = name => form.elements.namedItem(name);
    let rowAccount = account.trading_accounts && options.tradingAccount;
    field('trading_account').replaceChildren();
    field('trading_account').value = '';
    field('side').value = 'buy';
    const owners = strategyOptions();
    field('strategy').innerHTML = `<option value="">请选择策略</option>${owners}`;
    field('from_strategy').innerHTML = owners;
    const today = shanghaiToday();
    field('date').value = options.edit?.date || options.date || today;
    field('date').min = options.edit ? account.min_date : account.trades?.[0]?.date || account.start_date || '';
    field('date').max = options.edit ? account.max_date : today;
    field('strategy').value = strategy;
    if (suggestion) {
      for (const key of ['side', 'code']) if (suggestion[key] !== undefined) field(key).value = suggestion[key];
    }
    if (field('side').value === 'cash_transfer') {
      field('strategy').value = strategy === 'holding_area' ? 'core' : strategy;
      field('from_strategy').value = account.cash_by_strategy.holding_area > 0 ? 'holding_area' :
        Object.keys(account.cash_by_strategy).find(key => key !== field('strategy').value && account.cash_by_strategy[key] > 0) || 'holding_area';
    }
    if (field('side').value === 'assign') {
      field('from_strategy').value = options.fromStrategy || strategy || 'holding_area';
      field('strategy').value = options.fromStrategy ? strategy : strategy === 'core' ? 'holding_area' : 'core';
      if (suggestion?.kind === 'fund') {
        field('strategy').value = ownerViews().find(row => row.id !== strategy && acceptsFunds(row))?.id || '';
      }
    }
    const securities = new Map(account.positions.map(row => [row.code, row.name]));
    for (const item of ownerViews()) {
      for (const code of Object.keys(item.target_weights || {})) if (code !== 'CASH' && !securities.has(code)) securities.set(code, code);
    }
    if (options.edit) {
      for (const key of ['side', 'date', 'code', 'qty', 'price', 'fee', 'strategy', 'from_strategy', 'amount']) {
        if (options.edit[key] !== undefined) field(key).value = options.edit[key];
      }
      field('funding').value = options.edit.funding === 'external' ? 'external' : 'cash';
    } else {
      field('funding').value = 'cash';
    }
    const kind = field('kind');
    kind.value = options.edit ? options.edit.kind || 'listed' : suggestion?.kind || '';
    const fundOwnerIds = new Set(ownerViews().filter(acceptsFunds).map(row => row.id));
    let suggestionSignature;

    function buildDraftPayload() {
      const side = field('side').value;
      const payload = {date: field('date').value, side};
      if (side === 'assign') {
        Object.assign(payload, {
          code: field('code').value,
          qty: field('qty').value === '' ? null : Number(field('qty').value),
          strategy: field('strategy').value,
          from_strategy: field('from_strategy').value,
        });
        if (kind.value) payload.kind = kind.value;
      } else if (['buy', 'sell'].includes(side)) {
        Object.assign(payload, {
          code: field('code').value,
          qty: field('qty').value === '' ? null : Number(field('qty').value),
          price: field('price').value === '' ? null : Number(field('price').value),
          strategy: field('strategy').value,
        });
        if (options.edit || field('fee').value !== '') payload.fee = field('fee').value === '' ? null : Number(field('fee').value);
        if (side === 'buy') payload.funding = field('funding').value;
      } else {
        Object.assign(payload, {
          amount: field('amount').value === '' ? null : Number(field('amount').value),
          strategy: field('strategy').value,
        });
        if (side === 'cash_transfer') payload.from_strategy = field('from_strategy').value;
      }
      const tradingAccount = rowAccount || field('trading_account').value;
      if (account.trading_accounts && side !== 'cash_transfer' && tradingAccount) {
        payload.trading_account = tradingAccount;
      }
      return payload;
    }

    function syncFormChrome() {
      const side = field('side').value;
      const trade = ['buy', 'sell'].includes(side);
      const assign = side === 'assign';
      const cashTransfer = side === 'cash_transfer';
      const internal = assign || cashTransfer;
      const mode = trade ? 'trade' : assign ? 'assign' : cashTransfer ? 'cash_transfer' : 'cash';
      field('side').parentElement.hidden = internal;
      document.querySelector('#event-title').textContent = options.edit ? '修改历史记账' : assign ? '持仓划转' : cashTransfer ? '现金划转' : trade ? '记录买卖成交' : '记录出入金 / 分红';
      document.querySelectorAll('[data-entry-mode]').forEach(button => {
        button.classList.toggle('active', button.dataset.entryMode === mode);
        button.setAttribute('aria-pressed', button.dataset.entryMode === mode);
      });
      for (const option of field('side').options) {
        const group = ['buy', 'sell'].includes(option.value) ? 'trade' : ['assign', 'cash_transfer'].includes(option.value) ? option.value : 'cash';
        option.hidden = group !== mode;
        option.disabled = group !== mode;
      }
      document.querySelectorAll('[data-trade-field]').forEach(label => {
        const input = label.querySelector('input,select');
        const shown = trade || (assign && !['price', 'fee'].includes(input.name));
        label.hidden = !shown;
        input.disabled = !shown;
      });
      field('strategy').parentElement.hidden = false;
      field('strategy').disabled = false;
      const source = field('from_strategy');
      source.parentElement.hidden = !internal;
      source.disabled = !internal;
      field('strategy').parentElement.firstChild.textContent = internal ? '转入策略' : '策略';
      document.querySelector('#entry-qty-label').textContent = assign ? '划转份额' : '成交份额';
      document.querySelector('[data-cash-field]').hidden = trade || assign;
      field('amount').disabled = trade || assign;
      document.querySelector('#entry-funding-field').hidden = side !== 'buy';
      field('funding').disabled = side !== 'buy';
      field('amount').parentElement.firstChild.textContent = cashTransfer ? '划转金额 / 元' : side === 'withdraw' ? '转出金额 / 元' : '到账金额 / 元';
      const owner = internal ? source.value : field('strategy').value;
      const code = field('code').value;
      reference.hidden = !(trade && referenceQty > 0 && side === suggestion?.side && code === suggestion.code && owner === strategy);
      if (!reference.hidden) document.querySelector('#entry-reference-qty').textContent = `建议${side === 'sell' ? '减持' : '增持'}约 ${number(referenceQty)} 份`;
      const all = document.querySelector('#entry-all');
      all.hidden = !['sell', 'assign'].includes(side);
      all.textContent = assign ? '全部划转' : '全部卖出';
      save.textContent = options.edit ? '保存修改' : '保存记账';
      next.textContent = '保存并继续';
    }

    function applyPreview(data) {
      lastPreview = data;
      const side = field('side').value;
      const trade = ['buy', 'sell'].includes(side);
      const assign = side === 'assign';
      const cashTransfer = side === 'cash_transfer';
      const internal = assign || cashTransfer;
      const holding = data.holding || {};
      const isFund = holding.kind === 'fund';
      const accountSelect = field('trading_account');
      const location = renderCustodySelect(accountSelect, data.custody);
      // 来源账户不可用时，不能悄悄采用预览返回的默认账户。
      const accountMismatch = rowAccount && location?.id !== rowAccount;
      if (accountMismatch) {
        if (!accountSelect.querySelector('option[value=""]')) accountSelect.prepend(new Option('请选择交易账户', ''));
        accountSelect.value = '';
      }
      kind.disabled = !holding.ambiguous;
      document.querySelector('#entry-kind-field').hidden = !holding.ambiguous;
      const shareStep = holding.share_step || (side === 'buy' ? '100' : '1');
      field('qty').min = shareStep;
      field('qty').step = shareStep;

      const owner = data.owner || (internal ? field('from_strategy').value : field('strategy').value);
      const ownerName = strategyName(owner);
      const code = field('code').value;
      const sig = assign ? `${owner}:${(holding.choices || []).map(c => c.code).join(',')}` : 'default';
      if (sig !== suggestionSignature) {
        suggestionSignature = sig;
        const choices = assign ? new Map((holding.choices || []).map(c => [c.code, c.name])) : securities;
        document.querySelector('#entry-securities').innerHTML = [...choices]
          .map(([value, name]) => `<option value="${esc(value)}">${esc(name)}</option>`).join('');
      }
      const chooseKind = Boolean(holding.ambiguous && !kind.value);
      document.querySelector('#entry-code-label').textContent = isFund ? '基金代码' : assign ? '标的代码' : '证券代码';
      document.querySelector('#entry-security').textContent = chooseKind ? '同一代码有两类持仓，请选择标的类型'
        : holding.code_label ? holding.code_label
        : assign ? '可输入代码，或从转出组合的持仓中选择'
        : code.length === 6 ? '请核对证券代码' : '可输入代码，或从已有持仓中选择';

      for (const option of field('strategy').options) {
        option.disabled = Boolean(isFund && option.value && !fundOwnerIds.has(option.value));
        if (option.value) option.textContent = internal ? strategyName(option.value) : `${strategyName(option.value)} · ${money(account.cash_by_strategy[option.value])} 元现金`;
      }

      const held = accountMismatch ? 0 : holding.held || 0;
      document.querySelector('#entry-all').disabled = held <= 0;
      const shares = (isFund ? fundShares : number)(held);
      const context = document.querySelector('#entry-context');
      context.textContent = !ownerName ? '请选择本笔记账所属的策略。'
        : assign ? (code && !chooseKind ? `${ownerName}可划转 ${shares} 份` : '选择持仓后查看可划转份额。')
        : `${ownerName}现金 ${money(data.owner_cash)} 元${trade && code ? ` · 持有 ${shares} 份` : ''}`;
      if (accountMismatch) context.textContent = '原交易账户不适用于当前记录，请核对策略并重新选择交易账户。';
      else if (location?.id && !assign) context.textContent += ` · ${accountSelect.selectedOptions[0].text} 现金 ${money(location.cash)} 元`;
      if (assign && held > 0) context.textContent += '。划转前的盈亏归转出策略，之后归转入策略。';

      const feeInput = field('fee');
      const hasRule = Boolean(data.fee_kind && !options.edit && account.trade_fees?.[data.fee_kind]);
      document.querySelector('#entry-fee-label').textContent = hasRule ? '手续费 / 元（可按交割单修正）' : '手续费 / 元';
      feeInput.placeholder = data.automatic_fee && finite(data.amount) ? `${money(data.fee)} 元（自动）` : hasRule ? '按账户费率自动计算' : '0';

      const preview = document.querySelector('#event-preview');
      preview.hidden = accountMismatch || assign || !finite(data.amount) || !(data.amount > 0);
      const feeDetails = data.automatic_fee
        ? ` · 佣金 ${money(data.commission)} 元${data.fee_kind === 'stock' && side === 'sell' ? ` · 印花税 ${money(data.stamp_duty)} 元` : ''}`
        : '';
      if (preview.hidden) preview.textContent = '';
      else if (cashTransfer) {
        preview.textContent = `${ownerName}划出 ${money(data.amount)} 元后剩余 ${money(data.owner_cash_after)} 元；${strategyName(field('strategy').value)}收到后余额 ${money(data.target_cash_after)} 元。账户总现金不变。`;
      } else if (side === 'buy' && field('funding').value === 'external') {
        preview.textContent = `成交金额 ${money(data.amount)} 元 · 手续费 ${money(data.fee || 0)} 元${feeDetails}。外部直买 · 不扣${ownerName || '所选策略'}现金，计入累计净投入。`;
      } else {
        const delta = data.cash_delta || 0;
        preview.textContent = `${trade ? `成交金额 ${money(data.amount)} 元 · 手续费 ${money(data.fee || 0)} 元${feeDetails}。` : ''}现金${delta >= 0 ? '增加' : '减少'} ${money(Math.abs(delta))} 元；${ownerName || '所选策略'}记账后余额 ${finite(data.owner_cash_after) ? money(data.owner_cash_after) : '—'} 元。`;
      }

      confirmationReason = data.confirmation_reason || '';
      for (const name of ['code', 'qty', 'amount', 'price', 'strategy']) field(name).setCustomValidity('');
      if (data.validation_error && data.validation_field && field(data.validation_field)) {
        field(data.validation_field).setCustomValidity(data.validation_error);
      }
      const validation = document.querySelector('#entry-validation');
      validation.hidden = !data.validation_error;
      validation.textContent = data.validation_error || '';
      armedNote.textContent = confirmationReason ? `${confirmationReason}。提交时需再次确认。` : (data.magnitude_hint || '');
      armedNote.hidden = Boolean(data.validation_error) || !armedNote.textContent;
    }

    function requestPreview(immediate = false) {
      return session.runPreview(async isStale => {
        const side = field('side').value;
        const refPrice = ['buy', 'sell'].includes(side) && !options.edit && field('code').value === suggestion?.code && side === suggestion?.side
          ? suggestion?.price : null;
        try {
          const data = await accountRequest(API.etf.eventPreview, {
            revision: account.revision,
            event_id: options.edit?.id || null,
            reference_price: finite(refPrice) ? Number(refPrice) : null,
            payload: buildDraftPayload(),
          });
          if (isStale()) return false;
          applyPreview(data);
          return !rowAccount || data.custody?.selected === rowAccount;
        } catch (failure) {
          if (!isStale()) {
            error.textContent = failure.message;
            error.hidden = false;
          }
          return false;
        }
      }, {immediate});
    }

    function handleInput(event) {
      if (event?.target === field('trading_account')) rowAccount = field('trading_account').value;
      if (event?.target === field('code') || event?.target === field('from_strategy')) {
        kind.value = '';
        delete field('trading_account').dataset.context;
      }
      session.resetRequestId();
      error.hidden = true;
      confirmedSubmitter = null;
      syncFormChrome();
      requestPreview();
    }
    form.onchange = form.oninput = handleInput;
    document.querySelectorAll('[data-entry-mode]').forEach(button => button.onclick = () => {
      const mode = button.dataset.entryMode;
      if (mode !== 'trade') rowAccount = '';
      const side = mode === 'trade' ? 'buy' : mode === 'cash' ? 'deposit' : mode;
      for (const option of field('side').options) option.disabled = false;
      field('side').value = side;
      kind.value = '';
      if (['assign', 'cash_transfer'].includes(mode) && field('from_strategy').value === field('strategy').value) {
        field('strategy').value = field('from_strategy').value === 'core' ? 'holding_area' : 'core';
      }
      confirmedSubmitter = null;
      syncFormChrome();
      requestPreview(true);
    });
    document.querySelector('#entry-all').onclick = () => {
      field('qty').value = lastPreview?.holding?.held || '';
      form.oninput();
    };
    document.querySelector('#entry-use-reference').onclick = () => {
      field('qty').value = referenceQty;
      form.oninput();
      field('qty').focus();
    };
    document.querySelector('#event-cancel').onclick = () => session.close();
    form.onsubmit = async event => {
      event.preventDefault();
      if (session.saving || fields.disabled) return;
      if (!await requestPreview(true)) return;
      if (!form.reportValidity()) return;
      const submitter = event.submitter === next ? next : save;
      const keepOpen = submitter === next;
      if (confirmationReason && confirmedSubmitter !== submitter) {
        confirmedSubmitter = submitter;
        const amount = finite(lastPreview?.amount) ? lastPreview.amount : Number(field('qty').value) * Number(field('price').value);
        submitter.textContent = `确认${keepOpen ? '并继续' : '记入'} ${money(amount)} 元`;
        armedNote.textContent = `${confirmationReason}。检查无误后，再点一次「${submitter.textContent}」。`;
        armedNote.hidden = false;
        return;
      }
      session.saving = true; save.disabled = true; next.disabled = true; fields.disabled = true; error.hidden = true;
      const side = field('side').value;
      const payload = {request_id: session.requestId, revision: account.revision, ...buildDraftPayload()};
      if (options.edit) payload.event_id = options.edit.id;
      if (lastPreview?.holding?.kind === 'fund' && side === 'assign') payload.kind = 'fund';
      if (payload.fee === null) delete payload.fee;
      async function finish() {
        session.saving = true;
        refresh.disabled = true;
        try {
          await reloadAccount();
        } catch (failure) {
          session.saving = false; refresh.disabled = false; refresh.hidden = false;
          error.textContent = '本笔已保存，账户刷新失败。请点击“刷新账户”核对后继续。'; error.hidden = false;
          return;
        }
        session.saving = false;
        if (!keepOpen) dialog.close();
        const receipt = showEntryReceipt(options.edit?.id || payload.request_id, !!options.edit);
        if (keepOpen) {
          openEntry(currentAccount(), {side}, payload.strategy, {
            date: payload.date,
            fromStrategy: payload.from_strategy,
            success: `${payload.date} · ${receipt}。可继续记下一笔。`,
          });
        }
      }
      refresh.onclick = finish;
      try {
        await accountRequest(options.edit ? API.etf.eventEdit : API.etf.event, payload);
      } catch (failure) {
        session.saving = false; fields.disabled = false;
        error.textContent = failure.message; error.hidden = false; save.disabled = false; next.disabled = false;
        return;
      }
      await finish();
    };
    syncFormChrome();
    if (!dialog.open) dialog.showModal();
    requestPreview(true);
    field(['buy', 'sell', 'assign'].includes(field('side').value) ? suggestion?.code && strategy ? 'qty' : 'code' : 'amount').focus();
  };
}
