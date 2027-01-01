import { esc, finite, accountRequest } from './ui-core.js';
import { API } from './endpoints.js';
import { money, acceptsFunds, fundShares, shanghaiToday, SIDES } from './dashboard-format.js';
import { custodyName, renderCustodySelect } from './trading-accounts.js';
import { createDialogSession, fillFundName } from './draft-dialog.js';

export function createFundTradeDialog({
  ownerViews, strategyOptions, strategyName, fundDisplayName, reloadAccount, showEntryReceipt, openSellReminder,
}) {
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
    const redemptionCashDate = field('expected_cash_date');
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
    let manualQty = !!edit, fetchedNavKey, feeCode, manualRedemptionNav = false, manualCashDate = false, lastPreview = null;
    const nameState = {};
    const today = shanghaiToday();
    const session = createDialogSession(dialog);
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
    const saveLabel = installment ? '确认补记' : edit ? '保存修改' : receipt ? '登记实收' : registerRedemption ? '保存赎回' : '保存记账';
    save.textContent = saveLabel;
    error.hidden = true;
    const installmentTitle = installment?.row.restoration_terms ? '重新补记定投' : '手动补记定投';
    document.querySelector('#fund-title').textContent = installment ? installmentTitle : edit?.receipt_only ? '更正赎回实收'
      : historical ? (edit ? '修改已有持仓' : '登记已有持仓')
      : confirming ? '修改已确认申购' : edit ? `修改${SIDES[side]}` : receipt ? '登记赎回实收' : SIDES[side];
    document.querySelector('#fund-help').textContent = installment
      ? (installment.row.possible_manual ? '账本已有同日同额的手动申购。请核对基金 App，确认这笔扣款尚未登记后再补记。' : '请先核对基金 App 的实际扣款。扣款计入在途资金，之后按公布净值确认份额。')
      : historical ? '纳入账户当天扣减现金并计入份额。原始买入日用于计算持有期。'
      : pending ? '按申购日期扣款。到确认日且查到对应净值后自动入账。跨日受理可调整净值日。'
      : confirming ? `份额已于 ${edit.date} 入账。修改申购日期会移动扣款流水，确认份额默认保留。` : reminder
      ? `由预约卖出转入赎回（买入 ${reminder.buy_date} · 目标满 ${reminder.target_days} 天）；保存后将自动完结该预约提醒。`
      : registerRedemption
      ? '默认按 0% 赎回费率自动确认；查到净值日公布净值即扣份额转入在途，到预计到账日自动结转成可用现金。有差异可改费率或事后更正实收。'
      : confirmedRedemption ? `按净值算得 ${money(linkedRedemption.amount)} 元。请填平台实际到账金额及日期；不会重复扣份额。`
      : '请按平台实际到账金额记账。';
    redemptionOptions.hidden = !registerRedemption;
    redemptionOptions.open = false;
    redemptionNav.disabled = !registerRedemption;
    redemptionNav.oninvalid = () => { redemptionOptions.open = true; };
    redemptionCashDate.disabled = !registerRedemption;
    redemptionCashDate.oninvalid = () => { redemptionOptions.open = true; };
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
    if (registerRedemption) {
      field('redemption_rate').value = reminder && finite(reminder.target_fee_rate) ? reminder.target_fee_rate : '0';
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

    const redemptionRate = () => field('redemption_rate').value === '' ? 0 : Number(field('redemption_rate').value);
    const redemptionNavDay = () => redemptionNav.value || field('date').value;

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
        payload.nav_date = redemptionNavDay();
        payload.auto_confirm = true;
        payload.redemption_rate = redemptionRate();
        if (manualCashDate) payload.expected_cash_date = redemptionCashDate.value || null;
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
        redemptionCashDate.min = redemptionNavDay();
        let arrivalLabel = '预计下个交易日到账';
        if (redemptionCashDate.value) arrivalLabel = `预计 ${redemptionCashDate.value} 到账`;
        else if (manualCashDate) arrivalLabel = '暂不自动结转';
        document.querySelector('#fund-redemption-nav-summary').textContent = `净值日 ${redemptionNav.value || '随申请日'} · ${arrivalLabel}（可改）`;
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
        if (!manualCashDate && data.fund?.expected_cash_date) {
          redemptionCashDate.value = data.fund.expected_cash_date;
          syncFormChrome();
        }
        const navPrice = account.fund_positions?.[currentCode]?.nav;
        const qtyNum = Number(field('qty').value);
        const rateNum = redemptionRate();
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
      return session.runPreview(async isStale => {
        try {
          const data = await accountRequest(API.etf.eventPreview, {
            revision: account.revision,
            event_id: edit?.id || null,
            payload: buildDraftPayload(),
          });
          if (isStale()) return false;
          applyPreview(data);
          return true;
        } catch (failure) {
          if (!isStale()) showError(failure.message);
          return false;
        }
      }, {immediate});
    }

    form.oninput = event => {
      if (event?.target === field('code')) {
        fillFundName(session, field('code'), fundName, nameState, fundDisplayName);
      }
      if (event?.target === field('fee_kind') || event?.target === field('fee')) feeCode = field('code').value;
      if (event?.target === field('qty')) manualQty = !!field('qty').value;
      if (event?.target === redemptionNav) {
        manualRedemptionNav = !!redemptionNav.value && redemptionNav.value !== field('date').value;
      }
      if (event?.target === redemptionCashDate) {
        manualCashDate = true;
      } else if (event?.target === redemptionNav || (event?.target === field('date') && registerRedemption)) {
        manualCashDate = false;
        redemptionCashDate.value = '';
      }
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
      session.resetRequestId();
      error.hidden = true;
      syncFormChrome();
      requestPreview();
    };
    syncFormChrome();
    requestPreview(true);

    if (receipt && !confirmedRedemption && (receipt.nav_date || receipt.date)) {
      const help = document.querySelector('#fund-help');
      const active = () => session.isActive();
      const quoteRequestId = session.requestId;
      const rate = receipt.redemption_rate ?? 0;
      help.textContent = '正在查询赎回净值；也可直接填写平台实际到账金额。';
      void accountRequest(API.etf.fundNav, {redemption_id: receipt.id}).then(result => {
        if (!active()) return;
        help.textContent = `净值日 ${result.date} · 赎回费率 ${rate}% · 预计回款 ${money(result.estimated_amount)} 元。请按平台实收核对，可修改。`;
        if (session.requestId === quoteRequestId && !field('amount').value && result.estimated_amount > 0) {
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
        if (session.isActive() && field('code').value === targetCode && field('nav_date').value === targetDate) {
          field('nav').value = result.nav;
          fetchedNavKey = navKey();
          form.oninput();
        }
      } catch (failure) {
        if (session.isCurrent()) showError(failure.message);
      } finally {
        if (dialog.dataset.session === session.id) fetchNav.disabled = false;
      }
    };
    recalcQty.onclick = () => {
      manualQty = false;
      form.oninput();
    };
    document.querySelector('#fund-cancel').onclick = () => session.close();
    form.onsubmit = async event => {
      event.preventDefault();
      if (session.saving) return;
      session.cancelPreview();
      if (!session.saved && !(await requestPreview(true))) return;
      if (!session.saved && !form.reportValidity()) return;
      if (!session.saved && pending && (!field('nav_date').value || (!accountFee && !draftFeeObject()))) {
        return showError('请先确认申购日期和费用。');
      }
      if (!session.saved && buy && field('nav').value && !field('nav_date').value) return showError('请填写单位净值对应的日期。');
      session.saving = true;
      save.disabled = true;
      fields.disabled = true;
      error.hidden = true;
      try {
        if (!session.saved) {
          if (confirming && !field('nav').value) {
            options.open = true;
            if (!navDay.value || navDay.value > edit.date) return showError('净值日不能晚于份额确认日。');
            const quote = await accountRequest(API.etf.fundNav, {code: edit.code, date: navDay.value});
            field('nav').value = quote.nav;
            fetchedNavKey = navKey();
          }
          const payload = {
            request_id: session.requestId,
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
            payload.nav_date = redemptionNavDay();
            payload.redemption_rate = redemptionRate();
            if (manualCashDate || redemptionCashDate.value) {
              payload.expected_cash_date = redemptionCashDate.value || null;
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
          session.saved = true;
        }
        await reloadAccount();
        dialog.close();
        if (installment) installment.onSaved();
        else showEntryReceipt(edit?.id || session.requestId, !!edit);
      } catch (failure) {
        showError(session.saved ? '本笔已保存，可点击刷新账户核对。' : failure.message);
      } finally {
        session.saving = false;
        fields.disabled = session.saved;
        save.disabled = false;
        save.textContent = session.saved ? '刷新账户' : saveLabel;
      }
    };
    dialog.showModal();
    fillFundName(session, field('code'), fundName, nameState, fundDisplayName);
  }

  return openFundTrade;
}
