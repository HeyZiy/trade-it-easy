"""聚宽动态池跨资产/多行业轮动研究版（用法 2）。
点时建池（防未来函数）+ 指数去重 + 高相关聚类去重 + 20 日对数斜率 × R² + 分散持仓上限。
"""

from jqdata import *
import builtins
from datetime import timedelta
import math
import re
import numpy as np
import pandas as pd


# ========================= 核心参数 =========================
LOOKBACK_DAYS = 20
TARGET_COUNT = 3               # 扩池后适当分散，单标上限 1 / TARGET_COUNT
USE_R2_PENALTY = True          # True: slope * R²；False: 纯对数斜率
TRADE_TIME = '14:40'           # 与账户版调度时间一致，避开 14:57-15:00 收盘集合竞价

# 点时建池与双层去重参数
LISTED_MIN_DAYS = 365          # 上市满 N 自然日
LIQUIDITY_DAYS = 20            # 均成交额统计窗口（交易日）
LIQUIDITY_MIN = 30_000_000.0   # 20 日均成交额门槛（3000 万元）
CORR_WINDOW = 120              # 相关性估计窗口（交易日）
CORR_MIN_PERIODS = 90          # 有效重叠收益率最低天数
CORR_MAX = 0.80                # 高相关阈值（高于此值只留均额更高者；None 关闭）

# 交易成本与平台约束
COMMISSION = 0.0002
MIN_COMMISSION = 5.0
ROUND_LOT = 100
BATCH_SIZE = 50
PRICE_BATCH_SIZE = 100
CASH_FUND_PATTERN = '货币|快线|快钱'
SUFFIX_RE = re.compile(r'\.(?:XSHG|XSHE|SH|SZ|CSI)$')
NAME_CODE_RE = re.compile(r'[（(](\d{6}(?:\.(?:XSHG|XSHE|SH|SZ|CSI))?)[）)]')

# 兜底归并 FUND_INVEST_TARGET 常年未映射的实物/商品期货代表
MANUAL_GROUPS = {
    'MANUAL:GOLD': ['518880.XSHG', '518800.XSHG', '159934.XSHE', '159937.XSHE'],
    'MANUAL:NONFERROUS_FUT': ['159980.XSHE'],
    'MANUAL:SOYBEAN_FUT': ['159985.XSHE'],
    'MANUAL:CHEM_FUT': ['159981.XSHE'],
}


def initialize(context):
    set_benchmark('000300.XSHG')
    set_option('use_real_price', True)
    set_option('avoid_future_data', True)
    set_order_cost(OrderCost(open_tax=0, close_tax=0,
                             open_commission=COMMISSION, close_commission=COMMISSION,
                             close_today_commission=COMMISSION,
                             min_commission=MIN_COMMISSION), type='fund')
    set_slippage(FixedSlippage(0))
    g.strategy = DynamicEtfRotationStrategy()
    reset_statistics(context.portfolio.starting_cash)
    schedule_tasks()


def after_code_changed(context):
    unschedule_all()
    log.set_level('order', 'error')
    log.set_level('system', 'error')
    log.set_level('strategy', 'info')
    g.strategy = DynamicEtfRotationStrategy()
    reset_statistics(context.portfolio.total_value)
    schedule_tasks()


def schedule_tasks():
    run_daily(trade_handler, time=TRADE_TIME, reference_security='000300.XSHG')
    run_daily(after_market_close, time='after_close')


def reset_statistics(total_value):
    g.holding_stats = {}
    g.holding_days = {}
    g.yearly_performance = {}
    g.stats_last_total_value = float(total_value)


# ========================= 点时动态建池 =========================
def plain_code(code):
    return SUFFIX_RE.sub('', str(code).strip().upper())


def index_identity(row):
    """提取 ETF 跟踪指数标识，返回 (index_key, mapping_source)。"""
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


def classify_etfs(asof, batch_size=BATCH_SIZE):
    date = pd.Timestamp(asof).normalize()
    date_str = str(date.date())
    securities = get_all_securities(['fund'], date=date_str)
    if securities is None or securities.empty:
        return pd.DataFrame()
    etfs = securities[securities['type'].astype(str).str.lower() == 'etf'].copy()
    codes = sorted(etfs.index)
    if not codes:
        return pd.DataFrame()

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
        mapping = mapping[mapping.pub_date <= date]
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
    etfs['cash_like'] = etfs['display_name'].astype(str).str.contains(
        CASH_FUND_PATTERN, na=False)
    return etfs


def average_money(codes, date_str, days=LIQUIDITY_DAYS, batch_size=PRICE_BATCH_SIZE):
    if not codes:
        return pd.Series(dtype=float)
    records = []
    for offset in range(0, len(codes), batch_size):
        data = get_price(codes[offset:offset + batch_size], end_date=date_str,
                         count=days, frequency='daily', fields=['money'],
                         skip_paused=True, panel=False)
        if data is not None and not data.empty:
            if 'code' not in data.columns and len(codes[offset:offset + batch_size]) == 1:
                data = data.copy()
                data['code'] = codes[offset]
            records.append(data)
    if not records:
        return pd.Series(0.0, index=codes)
    means = pd.concat(records, ignore_index=True).groupby('code')['money'].mean()
    return means.reindex(codes).fillna(0.0).astype(float)


def correlation_dedup(ordered_codes, date_str, corr_max=CORR_MAX,
                      window=CORR_WINDOW, min_periods=CORR_MIN_PERIODS,
                      batch_size=PRICE_BATCH_SIZE):
    """按流动性降序遍历，剔除与已入选代表日收益相关系数 > corr_max 的冗余品种。"""
    if corr_max is None or len(ordered_codes) <= 1:
        return list(ordered_codes), []

    frames = []
    for offset in range(0, len(ordered_codes), batch_size):
        batch = ordered_codes[offset:offset + batch_size]
        data = get_price(batch, end_date=date_str, count=window + 1,
                         frequency='daily', fields=['close'],
                         fq='pre', skip_paused=False, panel=False)
        if data is not None and not data.empty:
            if 'code' not in data.columns and len(batch) == 1:
                data = data.copy()
                data['code'] = batch[0]
            frames.append(data)
    if not frames:
        return list(ordered_codes), []

    raw = pd.concat(frames, ignore_index=True).drop_duplicates(
        subset=['time', 'code'], keep='last')
    closes = raw.pivot(index='time', columns='code', values='close').sort_index()
    closes = closes.where(closes > 0)
    log_returns = np.log(closes).diff().iloc[1:]
    corr = log_returns.corr(min_periods=min_periods)

    kept = []
    dropped = []
    for code in ordered_codes:
        conflict = None
        if code in corr.index:
            for prior in kept:
                if prior not in corr.columns:
                    continue
                val = corr.at[code, prior]
                if pd.notna(val) and float(val) > corr_max:
                    conflict = (prior, float(val))
                    break
        if conflict is None:
            kept.append(code)
        else:
            dropped.append((code, conflict[0], conflict[1]))
    return kept, dropped


def build_dynamic_pool(asof, manual_groups=MANUAL_GROUPS):
    date = pd.Timestamp(asof).normalize()
    date_str = str(date.date())
    etfs = classify_etfs(asof)
    if etfs.empty:
        return [], {}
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

    etfs = etfs[etfs['pool_key'].notna()].copy()
    etfs = etfs.sort_index()
    start = pd.to_datetime(etfs['start_date'], errors='coerce')
    etfs = etfs[start.notna()
                & (start <= date - pd.Timedelta(days=LISTED_MIN_DAYS))].copy()
    if etfs.empty:
        return [], {'total': total, 'liquid': 0, 'index_rep': 0, 'final': 0}

    etfs['avg_money'] = average_money(etfs.index.tolist(), date_str)
    etfs = etfs[etfs['avg_money'] >= LIQUIDITY_MIN].copy()
    liquid_count = len(etfs)
    if etfs.empty:
        return [], {'total': total, 'liquid': 0, 'index_rep': 0, 'final': 0}

    etfs = etfs.sort_values('avg_money', ascending=False, kind='mergesort')
    index_rep = etfs.drop_duplicates(subset=['pool_key'], keep='first')
    ordered_codes = [str(code) for code in index_rep.index]
    kept_codes, dropped = correlation_dedup(ordered_codes, date_str)
    stats = {
        'total': total,
        'liquid': liquid_count,
        'index_rep': len(ordered_codes),
        'corr_dropped': len(dropped),
        'final': len(kept_codes),
    }
    return kept_codes, stats


# ========================= 打分与交易执行 =========================
def equal_weight_trend_score(prices, use_r2=USE_R2_PENALTY):
    log_prices = np.log(prices)
    relative_log = log_prices - log_prices[0]
    days = np.arange(len(prices), dtype=float)
    centered_days = days - days.mean()
    centered_y = relative_log - relative_log.mean()
    sxx = float(np.dot(centered_days, centered_days))
    syy = float(np.dot(centered_y, centered_y))
    if sxx <= 0 or syy <= 0:
        return 0.0
    sxy = float(np.dot(centered_days, centered_y))
    slope = sxy / sxx
    if not use_r2:
        return float(slope)
    r_squared = builtins.min(1.0, (sxy * sxy) / (sxx * syy))
    return float(slope * r_squared)


def affordable_shares(cash, price):
    if (not (math.isfinite(cash) and math.isfinite(price))
            or cash <= MIN_COMMISSION or price <= 0):
        return 0
    amount = builtins.min(cash - MIN_COMMISSION, cash / (1 + COMMISSION))
    return int(amount / price / ROUND_LOT) * ROUND_LOT


def _get_quote(quotes, code):
    try:
        return quotes[code]
    except (KeyError, TypeError):
        return None


def is_tradable_buy(quote):
    if quote is None:
        return False
    if getattr(quote, 'paused', False):
        return False
    price = float(getattr(quote, 'last_price', 0.0) or 0.0)
    if not math.isfinite(price) or price <= 0:
        return False
    high_limit = float(getattr(quote, 'high_limit', 0.0) or 0.0)
    if math.isfinite(high_limit) and high_limit > 0 and price >= high_limit - 1e-6:
        return False
    return True


class DynamicEtfRotationStrategy:
    def __init__(self):
        self.etf_pool = []
        self.pool_quarter = None

    def ensure_pool(self, context):
        dt = context.current_dt
        quarter = (dt.year, (dt.month - 1) // 3 + 1)
        if quarter == self.pool_quarter:
            return
        asof = getattr(context, 'previous_date', None) or (dt.date() - timedelta(days=1))
        codes, stats = build_dynamic_pool(asof)
        if codes:
            self.etf_pool = codes
            log.info('[动态建池 %dQ%d asof=%s] 全市场ETF=%d 均额达标=%d 指数去重=%d 相关剔除=%d 入选=%d' % (
                quarter[0], quarter[1], asof,
                stats.get('total', 0), stats.get('liquid', 0),
                stats.get('index_rep', 0), stats.get('corr_dropped', 0),
                stats.get('final', 0),
            ))
        else:
            log.error('[动态建池失败 %dQ%d asof=%s] 候选为空，沿用上期 (%d只)' % (
                quarter[0], quarter[1], asof, len(self.etf_pool)))
        self.pool_quarter = quarter

    def calculate_momentum_score(self, code, last_price):
        try:
            history = attribute_history(code, LOOKBACK_DAYS, '1d', ['close'],
                                        skip_paused=False, fq='pre')
            if history is None or len(history) < LOOKBACK_DAYS:
                return np.nan
            closes = np.asarray(history['close'].values[-LOOKBACK_DAYS:], dtype=float)
            prices = np.append(closes, float(last_price))
            if not np.isfinite(prices).all() or np.any(prices <= 0):
                return np.nan
            return equal_weight_trend_score(prices)
        except (KeyError, ValueError, TypeError, OverflowError):
            return np.nan

    def rank_and_filter(self, quotes):
        scores = {}
        for code in self.etf_pool:
            quote = _get_quote(quotes, code)
            if quote is None or getattr(quote, 'paused', False):
                continue
            score = self.calculate_momentum_score(code, quote.last_price)
            if math.isfinite(score) and score > 0:
                scores[code] = score
        return sorted(scores, key=lambda code: (-scores[code], code))

    def execute_trade(self, context):
        self.ensure_pool(context)
        if not self.etf_pool:
            return
        portfolio = context.portfolio
        quotes = get_current_data()
        targets = self.rank_and_filter(quotes)[:TARGET_COUNT]
        held = {code for code, position in portfolio.positions.items()
                if position.total_amount > 0}
        target_set = set(targets)
        if held == target_set:
            return
        exits = held - target_set
        for code in sorted(exits):
            order_target(code, 0)
        if not targets or builtins.any(self.position_shares(portfolio, code) for code in exits):
            return

        allocation = portfolio.total_value / TARGET_COUNT
        target_shares = {code: affordable_shares(allocation, quotes[code].last_price)
                         for code in targets}
        for code, shares in target_shares.items():
            held_shares = self.position_shares(portfolio, code)
            reduction = (held_shares - shares) // ROUND_LOT * ROUND_LOT
            if reduction > 0:
                order_target(code, held_shares - reduction)

        for code, shares in target_shares.items():
            if not is_tradable_buy(_get_quote(quotes, code)):
                continue
            held_shares = self.position_shares(portfolio, code)
            desired_buy = (shares - held_shares) // ROUND_LOT * ROUND_LOT
            affordable = affordable_shares(portfolio.available_cash, quotes[code].last_price)
            quantity = builtins.min(desired_buy, affordable)
            if quantity > 0:
                order(code, quantity)

    @staticmethod
    def position_shares(portfolio, code):
        position = portfolio.positions.get(code)
        return position.total_amount if position else 0

    def get_stock_name(self, code):
        info = get_security_info(code)
        return info.display_name if info else code


# ========================= 副图指标与年度统计 =========================
def record_execution_metrics(context, previous_value):
    """单边换手=(当日买入+卖出成交额)/(2×前次收盘净值)，不含费用。"""
    turnover = float('nan')
    exposure = float('nan')
    try:
        previous_value = float(previous_value)
        if not math.isfinite(previous_value) or previous_value <= 0:
            raise ValueError('前次收盘净值无效')
        traded = 0.0
        for trade in get_trades().values():
            price = float(trade.price)
            amount = abs(float(trade.amount))
            if not math.isfinite(price) or price <= 0 or not math.isfinite(amount):
                raise ValueError('实际成交价格或数量无效')
            traded += price * amount
        if not math.isfinite(traded):
            raise ValueError('实际成交额无效')
        turnover = traded / (2.0 * previous_value) * 100.0
    except Exception as error:
        log.error('[副图换手缺失] %s' % error)
    try:
        total = float(context.portfolio.total_value)
        if not math.isfinite(total) or total <= 0:
            raise ValueError('账户净值无效')
        invested = 0.0
        for position in context.portfolio.positions.values():
            if position.total_amount <= 0:
                continue
            value = float(position.value)
            if not math.isfinite(value) or value < 0:
                raise ValueError('实际持仓市值无效')
            invested += value
        if not math.isfinite(invested):
            raise ValueError('实际持仓总市值无效')
        exposure = invested / total * 100.0
    except Exception as error:
        log.error('[副图仓位缺失] %s' % error)
    record(**{'单边换手%': turnover, '实际仓位%': exposure})


def trade_handler(context):
    g.strategy.execute_trade(context)


def after_market_close(context):
    total = context.portfolio.total_value
    record_execution_metrics(context, getattr(g, 'stats_last_total_value',
                                              context.portfolio.starting_cash))

    year = context.current_dt.year
    if year not in g.holding_stats:
        if g.holding_stats:
            print_yearly_holding_stats(sorted(g.holding_stats)[-1])
        g.holding_stats[year] = {}

    year_stats = g.holding_stats[year]
    held = [code for code, position in context.portfolio.positions.items()
            if position.total_amount > 0]
    if held:
        g.holding_days[year] = g.holding_days.get(year, 0) + 1
        for code in held:
            year_stats[code] = year_stats.get(code, 0) + 1

    today = context.current_dt.date()
    if year not in g.yearly_performance:
        g.yearly_performance[year] = {
            'start_value': getattr(g, 'stats_last_total_value', None),
            'start_date': today,
        }
    g.yearly_performance[year]['end_value'] = float(total)
    g.yearly_performance[year]['end_date'] = today
    g.stats_last_total_value = float(total)


def print_yearly_holding_stats(year):
    year_stats = g.holding_stats[year]
    total_days = g.holding_days.get(year, 0)
    log.info("=" * 60)
    performance = getattr(g, 'yearly_performance', {}).get(year)
    if performance and performance['start_value'] is not None and performance['start_value'] > 0:
        start_value = performance['start_value']
        end_value = performance['end_value']
        yearly_return = (end_value / start_value - 1) * 100
        profit = end_value - start_value
        log.info(f"{year}年账户收益（{performance['start_date']} 至 {performance['end_date']}）")
        log.info(f"  年度收益率: {yearly_return:+.2f}% | 收益额: {profit:+,.2f}元")
        log.info(f"  期初资产: {start_value:,.2f}元 | 期末资产: {end_value:,.2f}元")
    else:
        log.info(f"{year}年账户收益: 暂无完整净值记录，需重新回测")
    log.info(f"{year}年持仓统计（持仓总天数: {total_days}天）")
    if total_days > 0:
        sorted_holdings = sorted(year_stats.items(), key=lambda x: x[1], reverse=True)
        for code, days in sorted_holdings:
            pct = days / total_days * 100
            name = g.strategy.get_stock_name(code)
            log.info(f"  {name}({code}): {days}天 ({pct:.1f}%)")
    else:
        log.info("  本年度无持仓")
    log.info("=" * 60)


def on_strategy_end(context):
    if not hasattr(g, 'holding_stats') or not g.holding_stats:
        return
    log.info("")
    log.info(" 最终年度收益及持仓统计报告（各年按实际统计区间计算） ")
    for year in sorted(g.holding_stats):
        print_yearly_holding_stats(year)
