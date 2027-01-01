import { accountRequest } from './ui-core.js';
import { API } from './endpoints.js';

export function createDialogSession(dialog, {delay = 80} = {}) {
  const id = crypto.randomUUID();
  let requestId = crypto.randomUUID();
  let saving = false;
  let saved = false;
  let seq = 0;
  let timer;

  dialog.dataset.session = id;
  dialog.oncancel = event => { if (saving) event.preventDefault(); };

  const isCurrent = () => dialog.open && dialog.dataset.session === id;
  const cancelPreview = () => {
    clearTimeout(timer);
    timer = undefined;
  };

  return {
    id,
    get requestId() { return requestId; },
    resetRequestId() {
      requestId = crypto.randomUUID();
      return requestId;
    },
    get saving() { return saving; },
    set saving(value) { saving = Boolean(value); },
    get saved() { return saved; },
    set saved(value) { saved = Boolean(value); },
    isCurrent,
    isActive: () => isCurrent() && !saving && !saved,
    cancelPreview,
    schedulePreview(fn, wait = delay) {
      cancelPreview();
      timer = setTimeout(fn, wait);
    },
    runPreview(fn, {immediate = false, wait = delay} = {}) {
      cancelPreview();
      const mySeq = ++seq;
      const isStale = () => mySeq !== seq || !isCurrent();
      const exec = () => fn(isStale);
      if (immediate) return exec();
      timer = setTimeout(exec, wait);
      return Promise.resolve();
    },
    close() {
      cancelPreview();
      if (!saving) dialog.close();
    },
  };
}

export async function fillFundName(session, input, hint, state, fundDisplayName) {
  const code = input.value;
  if (code === state.code) return;
  state.code = code;
  hint.textContent = fundDisplayName(code) || '';
  hint.hidden = !hint.textContent;
  if (hint.textContent || !/^\d{6}$/.test(code)) return;
  try {
    const {names} = await accountRequest(API.etf.fundNames, {codes: [code]});
    if (session.isCurrent() && input.value === code) {
      hint.textContent = names[code] || '';
      hint.hidden = !hint.textContent;
    }
  } catch {
    // 简称查询失败不影响表单操作。
  }
}
