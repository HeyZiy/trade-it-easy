const missing = value => value === null || value === undefined || (typeof value === 'number' && !Number.isFinite(value));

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
