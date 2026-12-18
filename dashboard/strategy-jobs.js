import { esc, accountRequest, requestJson } from './ui-core.js';
import { API } from './endpoints.js';
import { STRATEGY_LABELS } from './dashboard-format.js';

const STATUS_TEXT = {
  idle: '未启动',
  running: '运行中',
  success: '成功',
  failed: '失败',
  paused: '数据不完整，暂停',
  skipped: '今日跳过',
  dry_run: '只读试运行',
};

export function createStrategyJobs({ onCompleted } = {}) {
  let jobs = {};
  let timer = null;
  let loading = false;
  let ready = false;
  let notice = '';
  const container = () => document.querySelector('#strategy-actions');

  function render() {
    const section = container();
    if (!section) return;
    section.hidden = false;
    section.innerHTML = Object.entries(STRATEGY_LABELS).map(([key, label]) => {
      const job = jobs[key] || {};
      const running = job.status === 'running';
      const status = job.status || 'idle';
      const text = [STATUS_TEXT[status] || status, job.message || ''].filter(Boolean).join(' · ');
      return `<div class="strategy-job">
        <button type="button" class="secondary-button" data-run-strategy="${esc(key)}" ${running || !ready ? 'disabled' : ''}>启动${esc(label)}</button>
        <span class="strategy-job-status" data-strategy-status="${esc(key)}" data-status="${esc(status)}">${esc(text)}</span>
      </div>`;
    }).join('') + (notice ? `<span class="strategy-job-notice" role="alert">${esc(notice)}</span>` : '');
    section.querySelectorAll('[data-run-strategy]').forEach(button => {
      button.onclick = () => run(button.dataset.runStrategy, button);
    });
  }

  async function run(key, button) {
    const label = STRATEGY_LABELS[key];
    if (!window.confirm(`确认启动${label}？会更新投资账户建议、生成报告并推送通知。`)) return;
    button.disabled = true;
    notice = '';
    try {
      await accountRequest(API.strategies.run(key), {});
      await refresh();
    } catch (error) {
      notice = error.message;
      render();
    }
  }

  async function refresh() {
    if (loading) return;
    loading = true;
    const previous = jobs;
    try {
      const data = await requestJson(API.strategies.jobs, { cache: 'no-store' }, '暂时无法读取策略任务状态。');
      jobs = data.jobs || {};
      ready = true;
      notice = '';
      const completed = Object.keys(STRATEGY_LABELS).some(key =>
        previous[key]?.status === 'running' && jobs[key]?.status && jobs[key].status !== 'running');
      render();
      clearTimeout(timer);
      if (Object.values(jobs).some(job => job.status === 'running')) {
        timer = setTimeout(() => { refresh().catch(() => {}); }, 1500);
      }
      if (completed && onCompleted) await onCompleted();
    } catch (error) {
      notice = error?.message || '暂时无法读取策略任务状态。';
      render();
    } finally {
      loading = false;
    }
  }

  return { refresh };
}
