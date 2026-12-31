import { esc, accountRequest, requestJson } from './ui-core.js';
import { API } from './endpoints.js';
import { STRATEGY_LABELS } from './dashboard-format.js';

const STATUS_LABEL = {
  idle: '暂无结果', running: '计算中', success: '已完成', failed: '失败',
  paused: '未完成', skipped: '未运行', dry_run: '只读完成',
};
const triggerLabel = { cron: '定时', web: '手动', feishu: '飞书' };
const reportFile = job => String(job?.report || '').split(/[\\/]/).pop();
const receiptTime = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});
const button = (command, label, disabled = false, style = 'secondary-button', attrs = '') =>
  `<button type="button" class="${style}" data-strategy-command="${command}" ${disabled ? 'disabled' : ''} ${attrs}>${label}</button>`;

function resultLine(label, job, actions = '', preview = false) {
  const status = job?.status || 'idle';
  const when = Date.parse(job?.finished_at);
  const details = [preview ? '' : triggerLabel[job?.trigger], job?.message || STATUS_LABEL[status],
    Number.isFinite(when) ? receiptTime.format(when) : ''].filter(Boolean).join(' · ');
  return `<div class="strategy-result" data-status="${esc(status)}">
    <div class="strategy-result-copy"><strong>${label}</strong><p role="status">${esc(details)}</p></div>
    ${actions ? `<div class="strategy-result-actions">${actions}</div>` : ''}
  </div>`;
}

export function createStrategyJobs({ onCompleted } = {}) {
  const controls = () => document.querySelector('[data-strategy-controls]');
  const dialog = document.querySelector('#strategy-confirm');
  const form = dialog.querySelector('form');
  const submit = dialog.querySelector('#strategy-confirm-submit');
  const cancel = dialog.querySelector('#strategy-confirm-cancel');
  const dialogError = dialog.querySelector('#strategy-confirm-error');
  const changes = dialog.querySelector('#strategy-confirm-changes');
  const rendered = new WeakMap();
  const previews = {};
  const notices = {};
  let state, view, timer, refreshing, operation, intent;
  let refreshError = '';

  const active = () => Object.values(state?.jobs || {}).concat(Object.values(state?.previews || {}))
    .some(job => job.status === 'running');
  const publishBlock = panel => state?.manual_block || state?.publish_block ||
    (panel.dataset.canPublish !== 'true' ? '请先初始化投资账户。' : '');

  function render() {
    const panel = controls();
    if (!panel) return;
    const key = panel.dataset.strategyControls;
    const formal = state?.jobs?.[key];
    const preview = state?.previews?.[key];
    const file = reportFile(preview);
    const canRead = file && (preview.status === 'dry_run' || preview.status === 'paused');
    const reader = canRead && previews[key]?.runId === preview.run_id && previews[key];
    const busy = !!operation || active();
    const blocked = !state || busy || !!state.manual_block;
    const delivery = formal?.can_deliver && formal.run_id;
    const notice = notices[key];
    const reason = state?.manual_block || publishBlock(panel);
    // Preview HTML is sanitized by dashboard.py's report renderer; receipt and other dynamic text is escaped.
    const page = `<div class="strategy-run-toolbar">
      <div class="strategy-run-copy"><strong>手动计算</strong><p class="subtle">预览只看结果；正式重算更新建议，不推送、不改自选股。</p></div>
      <div class="strategy-run-buttons" role="group" aria-label="${STRATEGY_LABELS[key]}手动计算">
        ${button('preview', key === 'quality' ? '预览持仓资格' : '只读预览', blocked, 'primary-button')}
        ${key === 'quality' ? button('rank', '预览全池排名', blocked) : ''}
        ${button('publish', '正式重算', blocked || !!reason, 'secondary-button', reason ? 'aria-describedby="strategy-block"' : '')}
      </div>
    </div>
    <div class="strategy-feedback">
      ${reason ? `<p class="subtle" id="strategy-block">${esc(reason)}</p>` : ''}
      ${!state && !refreshError ? '<p class="subtle" role="status">正在读取运行状态…</p>' : ''}
      ${operation?.key === key ? `<p class="subtle" role="status">${esc(operation.label)}…</p>` : ''}
      ${refreshError ? `<p class="strategy-notice" role="status">${esc(refreshError)} ${button('refresh', '刷新状态', !!operation, 'text-button')}</p>` : ''}
      ${notice ? `<p class="strategy-notice" data-error="${notice.error}" role="${notice.error ? 'alert' : 'status'}">${esc(notice.text)}</p>` : ''}
    </div>
    <div class="strategy-results">
      ${resultLine(preview?.mode === 'rank' ? '排名预览' : '只读预览', preview,
        canRead ? button('preview-report', reader ? '收起预览' : '查看预览', false, 'text-button',
          `aria-expanded="${!!reader}" aria-controls="strategy-preview-body"`) : '', true)}
      <div id="strategy-preview-body" class="strategy-preview-body report-prose" ${reader ? '' : 'hidden'}>
        ${reader ? reader.html || `<p role="status">${esc(reader.error || '正在读取预览…')}</p>` : ''}
      </div>
      ${resultLine('正式运行', formal, delivery ? [
        button('formal-report', '查看报告', false, 'text-button'),
        button('notify', '推送报告', blocked, 'text-button'),
        key === 'quality' ? button('watchlist-preview', '预览妙想增删', blocked, 'text-button') : '',
      ].join('') : '')}
    </div>`;
    if (rendered.get(panel) === page) return;
    const focused = panel.contains(document.activeElement) && document.activeElement.dataset.strategyCommand;
    panel.innerHTML = page;
    rendered.set(panel, page);
    if (focused) panel.querySelector(`[data-strategy-command="${focused}"]:enabled`)?.focus({ preventScroll: true });
    panel.querySelectorAll('.strategy-preview-body table').forEach(table => {
      const wrap = document.createElement('div');
      wrap.className = 'report-table';
      table.replaceWith(wrap);
      wrap.append(table);
    });
  }

  function setState(next) {
    const completed = state && Object.entries(next.jobs || {}).some(([k, job]) => {
      const before = state.jobs?.[k];
      return job.status === 'success' && (before?.run_id !== job.run_id || before?.status === 'running');
    });
    state = next;
    if (completed) Promise.resolve().then(onCompleted).catch(() => {});
  }

  function refresh() {
    clearTimeout(timer);
    timer = null;
    if (operation || refreshing) return refreshing;
    refreshing = requestJson(API.strategies.jobs, { cache: 'no-store' }, '暂时无法读取运行状态。')
      .then(data => { setState(data); refreshError = ''; })
      .catch(() => { refreshError = '暂时无法刷新运行状态。'; })
      .finally(() => {
        refreshing = null;
        render();
        if (!operation && (controls() || active())) timer = setTimeout(refresh, active() ? 1500 : 30000);
      });
    return refreshing;
  }

  async function perform(key, label, request, showError = null) {
    if (operation) return;
    operation = { key, label };
    delete notices[key];
    render();
    try {
      await refreshing;
      await request();
    } catch (error) {
      if (showError) showError(error.message);
      else notices[key] = { text: error.message, error: true };
    } finally {
      operation = null;
      render();
      refresh();
    }
  }

  async function start(key, mode) {
    const { job } = await accountRequest(API.strategies.run(key), { mode });
    const bucket = mode === 'publish' ? 'jobs' : 'previews';
    if (bucket === 'previews') delete previews[key];
    setState({ ...state, [bucket]: { ...state[bucket], [key]: job } });
  }

  async function togglePreview(key) {
    const job = state.previews[key];
    if (previews[key]?.runId === job.run_id) { delete previews[key]; render(); return; }
    const reader = previews[key] = { runId: job.run_id };
    render();
    try {
      reader.html = (await requestJson(API.report(reportFile(job)), { cache: 'no-store' })).html;
    } catch {
      reader.error = '暂时无法读取预览，收起后可重新打开。';
    }
    render();
  }

  function confirm({ title, detail, label, plan, ...context }) {
    intent = context;
    dialog.querySelector('#strategy-confirm-title').textContent = title;
    dialog.querySelector('#strategy-confirm-detail').textContent = detail;
    dialogError.hidden = true;
    changes.hidden = !plan;
    changes.innerHTML = plan ? [['新增', plan.add], ['删除', plan.remove]].map(([name, codes]) =>
      `<div><strong>${name} ${codes.length} 只</strong><p>${codes.length ? esc(codes.join('、')) : '无'}</p></div>`).join('') : '';
    submit.textContent = label;
    submit.disabled = false;
    dialog.showModal();
  }

  cancel.onclick = () => dialog.close();
  dialog.addEventListener('cancel', event => { if (operation) event.preventDefault(); });
  dialog.addEventListener('close', () => {
    const { key, source } = intent || {};
    intent = null;
    const panel = controls();
    if (panel?.dataset.strategyControls === key) panel.querySelector(`[data-strategy-command="${source}"]:enabled`)?.focus({ preventScroll: true });
  });
  form.onsubmit = event => {
    event.preventDefault();
    if (!intent || submit.disabled || operation) return;
    const action = intent;
    cancel.disabled = submit.disabled = true;
    dialogError.hidden = true;
    void perform(action.key, '正在处理', async () => {
      if (action.mode) await start(action.key, action.mode);
      else {
        const result = await accountRequest(action.endpoint, action.payload);
        notices[action.key] = { text: result.message, error: !result.ok };
      }
      dialog.close();
    }, message => {
      dialogError.textContent = message;
      dialogError.hidden = false;
    }).finally(() => { cancel.disabled = false; });
  };

  document.querySelector('#account').addEventListener('click', event => {
    const control = event.target.closest('[data-strategy-command]');
    if (!control || control.disabled) return;
    const { strategyControls: key } = control.closest('[data-strategy-controls]').dataset;
    const source = control.dataset.strategyCommand;
    const title = STRATEGY_LABELS[key];
    if (source === 'preview' || source === 'rank') void perform(key, '正在启动只读预览', () => start(key, source));
    if (source === 'publish') confirm({ key, source, mode: 'publish', title: `正式重算 · ${title}`,
      detail: '会按当前规则和盘中行情重新计算，替换本策略的正式调仓建议。不写交易流水、不推送、不改妙想自选股。', label: '确认重算' });
    if (source === 'refresh') refresh();
    if (source === 'preview-report') void togglePreview(key);
    if (source === 'formal-report') {
      const heading = document.querySelector('#report-name');
      heading.focus({ preventScroll: true });
      heading.closest('.reports-section').scrollIntoView({ block: 'start' });
    }
    if (source === 'notify') confirm({ key, source, endpoint: API.strategies.notify(key), title: `推送报告 · ${title}`,
      detail: '向已配置的通知渠道发送当前正式报告，不重新计算。', label: '确认推送', payload: { run_id: state.jobs[key].run_id } });
    if (source === 'watchlist-preview') {
      const run_id = state.jobs[key].run_id;
      void perform(key, '正在读取妙想自选', async () => {
        const plan = await accountRequest(API.strategies.watchlistPreview(key), { run_id });
        if (!plan.add.length && !plan.remove.length) {
          notices[key] = { text: '妙想自选已与当前正式名单一致，无需同步。', error: false };
        } else if (controls()?.dataset.strategyControls === key) {
          confirm({ key, source, endpoint: API.strategies.watchlistSync(key), title: '核对妙想自选股增删',
            detail: '同步会将妙想自选股改为当前正式候选名单。请核对以下增删，未确认前不会改动自选股。',
            label: '确认同步', plan, payload: { run_id, revision: plan.revision } });
        }
      });
    }
  });

  function mount() {
    const key = controls()?.dataset.strategyControls;
    render();
    if (key && (key !== view || (!timer && !refreshing))) refresh();
    view = key;
  }
  return { mount };
}
