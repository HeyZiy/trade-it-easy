# -*- coding: utf-8 -*-
"""把 etf_pool.py 与诊断入口拼成一份可整文件粘贴到聚宽研究环境的脚本。

用法（项目根目录）:
    .conda/python.exe research/studies/etf/build_probe.py

产物: research/studies/etf/etf_pool_probe_jq.py
修改 etf_pool.py 后重新运行本脚本即可同步。
"""
from pathlib import Path

HERE = Path(__file__).resolve().parent

HEADER = """# -*- coding: utf-8 -*-
# 本文件由 build_probe.py 自动生成：etf_pool.py 全文 + 建池诊断入口。
# 用法：聚宽「研究环境」新建 notebook，整文件粘贴到一个单元格运行。
# 修改 etf_pool.py 后请重新运行 build_probe.py 同步，不要直接改本文件里的模块部分。

"""

TAIL = r'''

# ============================ 建池诊断入口 ============================
# 以下为快照盘点逻辑，不做交易，也不依赖回测框架。
import datetime

ASOF = None           # None = 今天之前最近一个交易日；也可手填，如 '2026-12-16'
MANUAL_GROUPS = None  # 人工归并未映射品种，如 {'GOLD': ['518880', '159934', '518800.XSHG']}
RUN_INVENTORY = False # True 时另跑 keep_unmapped + 零门槛盘点池（查询更慢）
SAVE_CSV = True
PRINT_ROWS = 60       # 控制台长名单最多打印行数；CSV 写全量


def _resolve_asof():
    if ASOF:
        return pd.Timestamp(ASOF).date()
    today = datetime.date.today()
    # 取今天之前最近一个交易日，避免盘中运行把当日不完整成交额算进去。
    days = get_trade_days(end_date=today - datetime.timedelta(days=1), count=1)
    return pd.Timestamp(days[-1]).date()


def _with_code(df):
    """把 ETF 代码索引还原成 code 列；兼容索引未命名的情况。"""
    out = df.reset_index()
    if 'code' not in out.columns:
        out = out.rename(columns={out.columns[0]: 'code'})
    return out


def _show(df, cols, headers, max_rows=None):
    max_rows = PRINT_ROWS if max_rows is None else max_rows
    if df is None or len(df) == 0:
        print('（无）')
        return
    view = df.loc[:, cols].copy()
    view.columns = headers
    if max_rows and len(view) > max_rows:
        print(view.head(max_rows).to_string(index=False))
        print('... 仅显示前 %d / %d 行，完整见 CSV' % (max_rows, len(view)))
    else:
        print(view.to_string(index=False))


def run_etf_pool_probe():
    asof = _resolve_asof()
    asof_str = str(asof)
    print('=' * 78)
    print('etf_pool 时点快照诊断  asof=%s' % asof_str)
    print('门槛: 上市满 %d 自然日; 近 %d 交易日均成交额 >= %.0f 万; 现金类正则 %r'
          % (LISTED_MIN_DAYS, LIQUIDITY_DAYS, LIQUIDITY_MIN / 1e4, CASH_FUND_PATTERN))
    print('=' * 78)

    snap = classify_etfs(asof)
    pool = build_pool(asof, manual_groups=MANUAL_GROUPS)

    # ---------- 与 build_pool 同口径重算一次，产出逐只状态与剔除原因 ----------
    work = snap.copy()
    cash = work[work['cash_like']].copy()
    work = work[~work['cash_like']].copy()

    if MANUAL_GROUPS:
        manual_map = {plain_code(code): str(key)
                      for key, group in MANUAL_GROUPS.items() for code in group}
        assigned = pd.Series([manual_map.get(plain_code(c)) for c in work.index],
                             index=work.index)
        fill = work['pool_key'].isna() & assigned.notna()
        work.loc[fill, 'pool_key'] = assigned[fill]
        work.loc[fill, 'index_key'] = assigned[fill]
        work.loc[fill, 'mapping_source'] = 'manual'

    unmapped = work[work['pool_key'].isna()].copy()
    mapped = work[work['pool_key'].notna()].sort_index()

    start = pd.to_datetime(mapped['start_date'], errors='coerce')
    cutoff = pd.Timestamp(asof) - pd.Timedelta(days=LISTED_MIN_DAYS)
    mature_mask = start.notna() & (start <= cutoff)
    too_new = mapped[~mature_mask].copy()
    mature = mapped[mature_mask].copy()

    mature['avg_money'] = average_money(mature.index.tolist(), asof_str,
                                        days=LIQUIDITY_DAYS)
    illiquid = mature[mature['avg_money'] < LIQUIDITY_MIN].copy()
    elig = mature[mature['avg_money'] >= LIQUIDITY_MIN].copy()
    elig = elig.sort_index().sort_values('avg_money', ascending=False, kind='mergesort')
    diag_selected = elig.drop_duplicates(subset=['pool_key'], keep='first')

    pool_codes = set(str(c) for c in pool['code'])
    diag_codes = set(str(c) for c in diag_selected.index)
    consistent = (pool_codes == diag_codes)

    unmapped['status'] = '未映射剔除'
    too_new['status'] = '上市不足'
    illiquid['status'] = '流动性不足'
    elig['status'] = '同池落选'
    elig.loc[elig.index.isin(pool_codes), 'status'] = '入选代表'

    # 明细纳入现金类，行数可与 ETF 总数直接对账；保留两列原始映射字段。
    cash['status'] = '现金类'
    cash['avg_money'] = 0.0
    detail = pd.concat([elig, illiquid, too_new, unmapped, cash])
    detail['avg_money'] = detail['avg_money'].fillna(0.0)
    detail = detail.sort_values(['status', 'avg_money'], ascending=[True, False],
                                kind='mergesort')

    # ---------- 概览 ----------
    print('\n[1] 概览')
    print('ETF 总数(含现金类): %d' % len(snap))
    print('  现金类剔除: %d' % len(cash))
    print('  未映射剔除: %d' % len(unmapped))
    print('  映射后候选: %d  (上市不足: %d, 流动性不足: %d, 合格候选: %d)'
          % (len(mapped), len(too_new), len(illiquid), len(elig)))
    print('  同池去重后最终代表: %d' % len(pool))
    print('  对账(build_pool 与逐只重算一致): %s' % ('一致' if consistent else '不一致!'))
    if not consistent:
        print('  build_pool 独有: %s' % sorted(pool_codes - diag_codes))
        print('  诊断独有: %s' % sorted(diag_codes - pool_codes))

    print('\n分类快照 mapping_source 分布:')
    print(snap['mapping_source'].value_counts().to_string())
    print('\n最终池 mapping_source 分布:')
    print(pool['mapping_source'].value_counts().to_string())

    # ---------- 最终池 ----------
    raw = _with_code(detail)[['code', 'traced_index_name', 'traced_index_code']]
    raw = raw.drop_duplicates('code')
    out = pool.merge(raw, on='code', how='left')
    out.insert(0, 'rank', range(1, len(out) + 1))
    out['avg_money_wan'] = (out['avg_money'] / 1e4).round(0)
    total_money = float(out['avg_money'].sum())
    print('\n[2] 最终标的池（%d 只，均额合计约 %.1f 亿）'
          % (len(out), total_money / 1e8))
    print('注: 一个 pool_key 只留一只；均额最高者入选，同额按代码升序。')
    _show(out, ['rank', 'code', 'display_name', 'pool_key',
                'mapping_source', 'avg_money_wan'],
          ['#', '代码', '名称', '暴露组(pool_key)', '来源', '20日均额(万)'],
          max_rows=len(out))

    # ---------- 同池合并明细 ----------
    rows = []
    for key, grp in elig.groupby('pool_key', sort=False):
        if len(grp) < 2:
            continue
        ordered = _with_code(grp)
        winner = ordered.iloc[0]
        losers = ordered.iloc[1:]
        loser_txt = '; '.join('%s %s %.0f万' % (r['code'], r['display_name'],
                                                r['avg_money'] / 1e4)
                              for _, r in losers.iterrows())
        rows.append(dict(pool_key=key, n=len(ordered),
                         winner='%s %s' % (winner['code'], winner['display_name']),
                         winner_wan=winner['avg_money'] / 1e4,
                         losers=loser_txt))
    collapse = pd.DataFrame(rows, columns=['pool_key', 'n', 'winner',
                                           'winner_wan', 'losers'])
    print('\n[3] 同暴露多只合格、被去重合并的组（%d 组）' % len(collapse))
    _show(collapse, ['pool_key', 'n', 'winner', 'winner_wan', 'losers'],
          ['暴露组', '候选数', '入选代表', '代表均额(万)', '同组落选'])

    # ---------- 剔除名单 ----------
    print('\n[4] 未映射且非现金类（默认剔除，%d 只）' % len(unmapped))
    unmapped_view = _with_code(unmapped)
    _show(unmapped_view, ['code', 'display_name'], ['代码', '名称'])

    print('\n[5] 现金类剔除（%d 只）' % len(cash))
    cash_view = _with_code(cash)
    _show(cash_view, ['code', 'display_name'], ['代码', '名称'])

    illum_sorted = illiquid.sort_values('avg_money', ascending=False)
    print('\n[6] 上市不足 %d 日（%d 只）' % (LISTED_MIN_DAYS, len(too_new)))
    tn_view = _with_code(too_new)
    _show(tn_view, ['code', 'display_name', 'start_date'],
          ['代码', '名称', '上市日期'])

    print('\n[7] 流动性不足（均额 < %.0f 万，%d 只；按均额从高到低）'
          % (LIQUIDITY_MIN / 1e4, len(illiquid)))
    il_view = _with_code(illum_sorted)
    il_view['avg_money_wan'] = (il_view['avg_money'] / 1e4).round(0)
    _show(il_view, ['code', 'display_name', 'avg_money_wan'],
          ['代码', '名称', '20日均额(万)'])

    # ---------- 落盘 ----------
    if SAVE_CSV:
        try:
            pool_path = 'etf_pool_%s.csv' % asof_str
            detail_path = 'etf_pool_detail_%s.csv' % asof_str
            out.to_csv(pool_path, index=False, encoding='utf-8-sig')
            d = _with_code(detail)
            d['avg_money_wan'] = (d['avg_money'] / 1e4).round(0)
            keep_cols = ['code', 'display_name', 'traced_index_name',
                         'traced_index_code', 'pool_key', 'index_key',
                         'mapping_source', 'start_date', 'avg_money_wan', 'status']
            d.loc[:, keep_cols].to_csv(detail_path, index=False,
                                       encoding='utf-8-sig')
            print('\n已保存: %s / %s' % (pool_path, detail_path))
        except Exception as exc:
            print('\nCSV 保存失败(不影响控制台结果): %r' % (exc,))

    # ---------- 可选：全量盘点池 ----------
    if RUN_INVENTORY:
        inv = build_pool(asof, keep_unmapped=True, liquidity_min=0, listed_days=0)
        print('\n[8] 盘点池 keep_unmapped=True 零门槛: %d 只（只用于盘点，不用于交易）'
              % len(inv))
        if SAVE_CSV:
            try:
                inv_path = 'etf_pool_inventory_%s.csv' % asof_str
                inv.to_csv(inv_path, index=False, encoding='utf-8-sig')
                print('已保存: %s' % inv_path)
            except Exception as exc:
                print('盘点池 CSV 保存失败: %r' % (exc,))

    print('\n诊断完成。')
    return pool, detail


if __name__ == '__main__':
    _pool, _detail = run_etf_pool_probe()
'''


def main():
    pool_src = (HERE / 'etf_pool.py').read_text(encoding='utf-8')
    out = HEADER + pool_src.rstrip() + '\n' + TAIL.lstrip('\n')
    target = HERE / 'etf_pool_probe_jq.py'
    target.write_text(out, encoding='utf-8', newline='\n')
    print('written %s (%d chars)' % (target, len(out)))


if __name__ == '__main__':
    main()