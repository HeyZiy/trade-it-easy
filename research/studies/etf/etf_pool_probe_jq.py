# -*- coding: utf-8 -*-
# 本文件由 build_probe.py 自动生成：etf_pool.py 全文 + 建池诊断入口。
# 用法：聚宽「研究环境」新建 notebook，整文件粘贴到一个单元格运行。
# 修改 etf_pool.py 后请重新运行 build_probe.py 同步，不要直接改本文件里的模块部分。

# -*- coding: utf-8 -*-
"""全市场指数ETF动态标的池——可复用建池模块。

把 etfs.py 的探索流程固化为可参数化、可测试的形态;reversal_v1.build_pool
是同一流程在天级策略里的内嵌版,新策略从这里复用。

流程与口径(与 reversal_v1.md 的股票池一节一致):
  1. get_all_securities(['fund'], date=asof) 选 type=etf;
  2. 分批查询 finance.FUND_INVEST_TARGET,公告日<=asof 下推到服务端;
  3. 只保留 asof 当日已生效的记录(start<=asof<end 或 end 为空),按公告日取
     每只最新一条——最新公告尚未生效或已终止时,不得顶掉仍生效的旧映射;
  4. 指数标识归一(见 plain_code / index_identity):官方六位代码去已知交易所
     后缀;非六位官方代码单列;名称括号提取六位代码,提取到多个不同代码视为
     歧义,退回名称组;仅名称的按标准化名称成组;两者皆无记 unmapped;
  5. 名称含货币/快线/快钱的产品剔除;仍未映射的产品按参数处理(见 build_pool);
  6. 上市满 listed_days 自然日;过去 liquidity_days 个交易日均成交额
     >= liquidity_min(按返回行均值,缺行不校验完整性,无数据记0);
  7. 每个 pool_key 保留均额最大的一只;同额按代码序取第一,结果确定。

平台依赖按模块级名字引用(get_all_securities / finance / query / get_price),
聚宽编辑器整文件粘贴可用;本地测试对模块对象桩替,见 tests/test_etf_pool.py。
"""
from jqdata import *
import re

import pandas as pd

def _info(text):
    """回测使用平台日志。研究环境的 log 可能是 NumPy 对数函数。"""
    try:
        info = getattr(log, "info", None)
    except NameError:
        info = None
    if callable(info):
        info(text)
    else:
        print(text)

# run_query 单次返回行数有上限,且每只基金可能有多条公告记录,一次全查可能
# 被静默截断;小批量配合服务端过滤更稳。50 是 reversal_v1 的保守值。
BATCH_SIZE = 50
# 多标的 get_price 同理:单次标的数过大容易超时,100 是本项目惯例。
PRICE_BATCH_SIZE = 100
LIQUIDITY_DAYS = 20           # 均额统计窗口(交易日)
LIQUIDITY_MIN = 30_000_000.0  # 20日均成交额门槛(元)
LISTED_MIN_DAYS = 365         # 上市满 N 自然日
CASH_FUND_PATTERN = '货币|快线|快钱'
# 只认这些后缀:后缀是交易所定位符,不是指数身份;不去后缀会把同一指数拆成多组。
SUFFIX_RE = re.compile(r'\.(?:XSHG|XSHE|SH|SZ|CSI)$')
NAME_CODE_RE = re.compile(r'[（(](\d{6}(?:\.(?:XSHG|XSHE|SH|SZ|CSI))?)[）)]')


def plain_code(code):
    """去交易所后缀并大写:000300.XSHG / 000300.SH / 000300 归一为 000300。"""
    return SUFFIX_RE.sub('', str(code).strip().upper())


def index_identity(row):
    """单只ETF的指数标识,返回 (index_key, mapping_source)。

    只归并已知后缀的六位代码;非六位官方代码(如HSI)不参与归并,单列一组,
    保留暴露但没有去重收益——单列是安全的,错并才是事故。名称提取到多个
    不同代码视为歧义,退回按标准化名称分组;两者皆无记 unmapped。
    """
    raw = row.get('traced_index_code')
    if pd.notna(raw) and str(raw).strip():
        token = plain_code(raw)
        if token.isdigit() and len(token) == 6:
            return token, 'official_code'
        return token, 'unmapped_code'
    name = row.get('traced_index_name')
    if not (pd.notna(name) and str(name).strip()):
        return None, 'unmapped'
    keys = {plain_code(token) for token in NAME_CODE_RE.findall(str(name).upper())}
    if len(keys) == 1:
        return keys.pop(), 'parsed_code'
    display = 'NAME:' + re.sub(r'\s+', '', str(name)).upper()
    return display, 'name_ambiguous' if keys else 'name_only'


def classify_etfs(asof, batch_size=BATCH_SIZE, *, securities=None):
    """点时全量分类快照:全市场ETF带 index_key / pool_key / mapping_source /
    cash_like。未映射的 index_key、pool_key 为 NaN;这里不做政策剔除,
    也不做流动性与上市期过滤,供策略参数与人工盘点使用。
    securities 可传入同一 asof 的完整基金名单，方便与 LOF 共用一次查询。
    """
    date = pd.Timestamp(asof).normalize()
    date_str = str(date.date())
    if securities is None:
        securities = get_all_securities(['fund'], date=date_str)
    if securities is None or securities.empty:
        raise ValueError('历史基金名单为空')
    etfs = securities[securities['type'].astype(str).str.lower() == 'etf'].copy()
    codes = sorted(etfs.index)
    if not codes:
        raise ValueError('历史ETF名单为空')

    records = []
    for offset in range(0, len(codes), batch_size):
        batch = codes[offset:offset + batch_size]
        result = finance.run_query(query(finance.FUND_INVEST_TARGET).filter(
            finance.FUND_INVEST_TARGET.code.in_(batch),
            finance.FUND_INVEST_TARGET.pub_date <= date_str))
        if result is not None and not result.empty:
            records.append(result)

    if records:
        mapping = pd.concat(records, ignore_index=True)
        for field in ['pub_date', 'start_date', 'end_date']:
            mapping[field] = pd.to_datetime(mapping[field])
        # 公告日服务端已过滤,此处兜底防截断或脏行。
        mapping = mapping[mapping.pub_date <= date]
        # 只用 asof 当日已生效的记录,再按公告日取每只最新一条;同一公告日
        # 多条时取结果顺序最后一条,不保证稳定。
        mapping = mapping[(mapping.start_date <= date)
                          & (mapping.end_date.isna() | (mapping.end_date > date))]
        mapping = mapping.sort_values('pub_date').drop_duplicates('code', keep='last')
        etfs = etfs.join(mapping.set_index('code')[
            ['traced_index_name', 'traced_index_code']])
    else:
        etfs['traced_index_name'] = None
        etfs['traced_index_code'] = None

    identities = [index_identity(row) for _, row in etfs.iterrows()]
    etfs['index_key'] = [key for key, _ in identities]
    etfs['mapping_source'] = [source for _, source in identities]
    etfs['pool_key'] = etfs['index_key']
    # 货币类产品无论是否映射都不是想要的暴露;名称匹配只做剔除标记。
    etfs['cash_like'] = etfs['display_name'].astype(str).str.contains(
        CASH_FUND_PATTERN, na=False)
    _info('分类 %s:ETF=%d 有标识=%d 未映射=%d 现金类=%d'
          % (date_str, len(etfs), int(etfs.index_key.notna().sum()),
             int(etfs.index_key.isna().sum()), int(etfs.cash_like.sum())))
    return etfs


def average_money(codes, date_str, days=LIQUIDITY_DAYS,
                  batch_size=PRICE_BATCH_SIZE):
    """过去 days 个交易日均成交额;skip_paused 缺行按实际返回行数平均,
    不逐日校验完整性,无数据记0。"""
    records = []
    for offset in range(0, len(codes), batch_size):
        data = get_price(codes[offset:offset + batch_size], end_date=date_str,
                         count=days, frequency='daily', fields=['money'],
                         skip_paused=True, panel=False)
        if data is not None and not data.empty:
            records.append(data)
    if not records:
        return pd.Series(0.0, index=codes)
    means = pd.concat(records, ignore_index=True).groupby('code')['money'].mean()
    return means.reindex(codes).fillna(0.0).astype(float)


def build_pool(asof, *, liquidity_min=LIQUIDITY_MIN, liquidity_days=LIQUIDITY_DAYS,
               listed_days=LISTED_MIN_DAYS, manual_groups=None,
               keep_unmapped=False, batch_size=BATCH_SIZE):
    """点时快照建池,返回 DataFrame(code / display_name / pool_key / index_key /
    mapping_source / avg_money),按均额降序。

    未映射产品的三种处理,由参数表达:
      默认           全部剔除(含黄金)——pool_key 的意义是“一个暴露一个名额”,
                     未知暴露无法安全去重;
      manual_groups  人工审核的显式名单 {组名: [ETF代码]},把确认同质的未映射
                     产品(如黄金)归并成组;用代码名单,不用名称正则;
      keep_unmapped  每只未映射产品自成一组,一个不漏,但同暴露会占多个名额,
                     去重保护失效;只用于盘点,不用于交易。
    """
    date = pd.Timestamp(asof).normalize()
    date_str = str(date.date())
    etfs = classify_etfs(asof, batch_size=batch_size)
    total = len(etfs)
    etfs = etfs[~etfs['cash_like']].copy()

    if manual_groups:
        manual = {plain_code(code): str(key)
                  for key, group in manual_groups.items() for code in group}
        assigned = pd.Series([manual.get(plain_code(code)) for code in etfs.index],
                             index=etfs.index)
        fill = etfs['pool_key'].isna() & assigned.notna()
        etfs.loc[fill, 'index_key'] = assigned[fill]
        etfs.loc[fill, 'pool_key'] = assigned[fill]
        etfs.loc[fill, 'mapping_source'] = 'manual'

    rest = etfs['pool_key'].isna()
    if keep_unmapped:
        etfs.loc[rest, 'pool_key'] = [plain_code(code) for code in etfs.index[rest]]
    else:
        etfs = etfs[~rest].copy()
    classifiable = len(etfs)

    etfs = etfs.sort_index()
    start = pd.to_datetime(etfs['start_date'], errors='coerce')
    etfs = etfs[start.notna()
                & (start <= date - pd.Timedelta(days=listed_days))].copy()
    listed = len(etfs)

    etfs['avg_money'] = average_money(etfs.index.tolist(), date_str,
                                      days=liquidity_days)
    etfs = etfs[etfs['avg_money'] >= liquidity_min].copy()
    liquid = len(etfs)

    # 稳定排序(聚宽旧版 pandas 不识别 kind='stable',用 mergesort 等价替代)
    # + 同额按代码序,去重结果确定。
    etfs = etfs.sort_values('avg_money', ascending=False, kind='mergesort')
    selected = etfs.drop_duplicates(subset=['pool_key'], keep='first')
    _info('建池 %s:ETF=%d 可归类=%d 上市满%d日=%d 均额≥%.0f万=%d 代表=%d'
          % (date_str, total, classifiable, listed_days, listed,
             liquidity_min / 1e4, liquid, len(selected)))

    rows = [dict(code=str(code), display_name=str(row['display_name']),
                 pool_key=str(row['pool_key']),
                 index_key=(None if pd.isna(row['index_key'])
                            else str(row['index_key'])),
                 mapping_source=str(row['mapping_source']),
                 avg_money=float(row['avg_money']))
            for code, row in selected.iterrows()]
    return pd.DataFrame(rows, columns=['code', 'display_name', 'pool_key',
                                       'index_key', 'mapping_source',
                                       'avg_money'])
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
