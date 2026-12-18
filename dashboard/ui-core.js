import { API } from './endpoints.js';

const missing = value => value === null || value === undefined || (typeof value === 'number' && !Number.isFinite(value));

export const esc = value => String(value ?? '—').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
export const finite = value => typeof value === 'number' && Number.isFinite(value);
export const quoteTime = value => new Date(value).toLocaleString('zh-CN', {timeZone: 'Asia/Shanghai', hour12: false});

export async function requestJson(path, options, fallbackError = '暂时无法读取报告，请稍后重试。') {
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw Error(data.error || fallbackError);
  return data;
}

export async function accountRequest(path, payload) {
  let response, result;
  try {
    response = await fetch(path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-Trade-Request': 'dashboard'},
      body: JSON.stringify(payload),
    });
    result = await response.json();
  } catch { throw Error('连接中断，请重试。'); }
  if (!response.ok) throw Error(result.error || (path === API.etf.refresh ? '估值暂时无法更新，请稍后重试。' : '保存失败，请重试。'));
  return result;
}

// 表头统一为「th 内文字按钮 + aria-sort」；数字列由调用方传入 numeric，同时用于右对齐。
export function sortTh(label, key, sort, numeric = false) {
  const active = sort.key === key;
  const arrow = active ? (sort.dir > 0 ? ' ▲' : ' ▼') : '';
  const order = active ? (sort.dir > 0 ? 'ascending' : 'descending') : 'none';
  return `<th scope="col"${numeric ? ' class="num"' : ''} aria-sort="${order}"><button type="button" class="text-button" data-sort-key="${key}">${label}${arrow}</button></th>`;
}

// 文本列首次点击升序，数字列首次点击降序；再次点击反向。
export function nextSort(sort, key, numeric = false) {
  return sort.key === key ? {key, dir: -sort.dir} : {key, dir: numeric ? -1 : 1};
}

// 缺失值恒排末尾，不随方向变化。
export function sortRows(rows, sort, valueOf) {
  if (!sort.key) return rows;
  return [...rows].sort((a, b) => {
    const left = valueOf(a, sort.key), right = valueOf(b, sort.key);
    const leftMissing = missing(left), rightMissing = missing(right);
    if (leftMissing !== rightMissing) return leftMissing ? 1 : -1;
    if (leftMissing) return 0;
    return (typeof left === 'string' ? left.localeCompare(right, 'zh') : left - right) * sort.dir;
  });
}
