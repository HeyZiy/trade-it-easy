"""行情原始表、价格矩阵、执行快照与股票及 ETF 复权；不管理登录态。"""
from collections.abc import Callable
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Dict, List
import pandas as pd
from data_provider.types import DataFetchError, safe_float
from .client import client
from ._utils import (_chunks, _tgw_codes, _normalize_map, _plain_code,
                     _resolve_cache_dir, date_range)

AMAZINGDATA_CACHE_DIR = _resolve_cache_dir()
_KLINE_CHUNK = 200
_FACTOR_CHUNK = 500
_SNAPSHOT_CHUNK = 32
_SHANGHAI = timezone(timedelta(hours=8))
logger = logging.getLogger(__name__)


def _snapshot_clock(stamp: pd.Timestamp) -> int:
    """SDK 的时钟参数采用 HHMMSSmmm 格式。"""
    return int(stamp.strftime('%H%M%S')) * 1000 + stamp.microsecond // 1000


def get_latest_prices(codes: List[str], *, now=None) -> dict[str, float]:
    """批量获取沪深股票/ETF 当天近期快照的 `last`，缺价不入结果。

    同一批使用北京时间的同一五分钟窗口，午休及盘后以该时段收盘为终点。
    """
    tgw_codes = list(dict.fromkeys(_tgw_codes(codes)))
    if not tgw_codes:
        return {}
    now = pd.Timestamp(now if now is not None else datetime.now(_SHANGHAI))
    now = now.tz_localize(_SHANGHAI) if now.tzinfo is None else now.tz_convert(_SHANGHAI)
    # SDK 时钟参数精确到毫秒，时区由交易所（北京时间）定义。
    end = now.floor('ms')
    midday = end.replace(hour=11, minute=30, second=0, microsecond=0)
    afternoon = end.replace(hour=13, minute=0, second=0, microsecond=0)
    close = end.replace(hour=15, minute=0, second=0, microsecond=0)
    if midday < end < afternoon:
        end = midday
    end = min(end, close)
    begin = max(end - timedelta(minutes=5), end.normalize())

    day = int(end.strftime('%Y%m%d'))
    begin_time, end_time = _snapshot_clock(begin), _snapshot_clock(end)
    try:
        market = client.get_market_data()
    except SystemExit as exc:
        raise DataFetchError('AmazingData 行情连接被中断') from exc
    prices = {}
    for batch in _chunks(tgw_codes, _SNAPSHOT_CHUNK):
        try:
            raw = market.query_snapshot(batch, begin_date=day, end_date=day,
                                        begin_time=begin_time, end_time=end_time)
        except (Exception, SystemExit) as error:
            logger.info('[AmazingData] %d 只近期快照查询失败: %s', len(batch), type(error).__name__)
            continue
        for code, frame in _normalize_map(raw, batch).items():
            price = _latest_price(frame, begin, end)
            if price is not None:
                prices[code] = price
    return prices


def _latest_price(frame: pd.DataFrame, begin: pd.Timestamp, end: pd.Timestamp) -> float | None:
    if not isinstance(frame, pd.DataFrame) or frame.empty or 'last' not in frame:
        return None
    if 'trade_time' in frame.columns:
        raw_times = frame['trade_time']
    elif isinstance(frame.index, pd.DatetimeIndex):
        raw_times = frame.index
    else:
        return None
    try:
        times = pd.DatetimeIndex(pd.to_datetime(raw_times, errors='coerce'))
    except (TypeError, ValueError):
        return None
    times = times.tz_localize(_SHANGHAI) if times.tz is None else times.tz_convert(_SHANGHAI)
    positions = ((times >= begin) & (times <= end)).nonzero()[0]
    if not len(positions):
        return None
    # 按交易所时间选择，不依赖 SDK 返回顺序；最新一笔价格无效时不偷用旧笔。
    latest = positions[times[positions].argmax()]
    price = safe_float(frame['last'].iloc[latest])
    return price if price is not None and math.isfinite(price) and price > 0 else None


def get_raw_kline(code_list, begin_date, end_date, period=None):
    """返回 SDK 格式代码→原始表。显式后缀保留指数/股票的区别，价格未复权。"""
    begin, end = date_range(begin_date, end_date)
    if not code_list:
        return {}
    if period is None:
        from AmazingData.utils.constant import Period
        period = Period.day
    market = client.get_market_data()
    result = {}
    for batch in _chunks(code_list, _KLINE_CHUNK):
        try:
            raw = market.query_kline(batch, begin_date=begin, end_date=end,
                                     period=getattr(period, "value", period))
        except SystemExit as exc:
            raise DataFetchError("AmazingData 查询被中断") from exc
        except Exception as exc:
            raise DataFetchError(f"AmazingData query_kline 失败: {exc}") from exc
        if not isinstance(raw, dict):
            raise DataFetchError("AmazingData query_kline 返回类型无效")
        for code in batch:
            frame = raw.get(code)
            if frame is not None and not frame.empty:
                result[code] = frame
    return result


def fetch_kline(codes, begin_date, end_date):
    """策略批量接口：6 位代码→SDK 原始表，保持现有调用口径。"""
    return {_plain_code(code): frame for code, frame in
            get_raw_kline(_tgw_codes(codes), begin_date, end_date).items()}


def get_kline(code_list, begin_date, end_date, period=None, fields=None):
    """官方价格矩阵接口：日期×代码；多字段列为 (field, code)，价格未复权。"""
    raw = get_raw_kline(code_list, begin_date, end_date, period)
    fields = ["open", "high", "low", "close", "volume", "amount"] if fields is None else fields
    matrices = {}
    for field in fields:
        series = {}
        for code, frame in raw.items():
            if field not in frame.columns:
                continue
            if "kline_time" not in frame.columns:
                raise DataFetchError("AmazingData K线缺少 kline_time")
            values = frame.set_index("kline_time")[field].copy()
            values.index = pd.DatetimeIndex(values.index)
            if values.index.hasnans or not values.index.is_unique:
                raise DataFetchError(f"AmazingData {code} K线日期无效或重复")
            series[code] = values.sort_index()
        if series:
            matrices[field] = pd.DataFrame(series)
    if not matrices:
        return pd.DataFrame()
    if len(matrices) == 1:
        return next(iter(matrices.values()))
    return pd.concat(matrices, axis=1, names=["field", "code"])


def get_close_price(code_list, begin_date, end_date):
    return get_kline(code_list, begin_date, end_date, fields=["close"])


def get_benchmark(benchmark_code="000300.SH", begin_date=None, end_date=None):
    if begin_date is None or end_date is None:
        from .basics import get_calendar
        calendar = get_calendar(data_type="int")
        begin_date = calendar[0] if begin_date is None else begin_date
        end_date = calendar[-1] if end_date is None else end_date
    close = get_close_price([benchmark_code], begin_date, end_date)
    if not close.empty:
        close = close.rename(columns={benchmark_code: "close"})
        close.index.name = "date"
    return close

def fetch_stock_code_info() -> pd.DataFrame:
    return client.get_base_data().get_code_info(security_type='EXTRA_STOCK_A_SH_SZ')


def fetch_execution_data(codes: List[str], begin: pd.Timestamp, end: pd.Timestamp):
    """当天证券信息和短窗口行情；不查次日才发布的历史信息表。"""
    if not codes:
        return pd.DataFrame(), {}
    try:
        info = fetch_stock_code_info()
        day = int(end.strftime('%Y%m%d'))

        frames = {}
        for batch in _chunks(_tgw_codes(codes), _SNAPSHOT_CHUNK):
            raw = client.get_market_data().query_snapshot(
                batch, begin_date=day, end_date=day,
                begin_time=_snapshot_clock(begin), end_time=_snapshot_clock(end))
            frames.update(_normalize_map(raw, batch))
        return info, frames
    except Exception as exc:
        raise DataFetchError(f'AmazingData 当天执行状态查询失败: {exc}') from exc


def fetch_adj_factors(codes: List[str], begin_date: str,
                      end_date: str) -> pd.DataFrame:
    """get_adj_factor 单次复权因子：index=交易日期，column=TGW 代码。

    仅作比例调整用（收益率/相对强弱对序列常数缩放不敏感），无需归一化。
    """
    base = client.get_base_data()
    os.makedirs(AMAZINGDATA_CACHE_DIR, exist_ok=True)
    frames = []
    for batch in _chunks(_tgw_codes(codes), _FACTOR_CHUNK):
        try:
            raw = base.get_adj_factor(
                batch, local_path=AMAZINGDATA_CACHE_DIR, is_local=False)
        except (Exception, SystemExit) as e:
            raise DataFetchError(f"AmazingData get_adj_factor 失败: {e}") from e
        if isinstance(raw, pd.DataFrame) and not raw.empty:
            raw = raw.copy(deep=False)
            raw.index = pd.to_datetime(raw.index).normalize()
            # 保留起点前一条以兼容原始接口，单次乘数不能跨日沿用。
            before = raw.loc[raw.index < pd.Timestamp(begin_date)].tail(1)
            window = raw.loc[(raw.index >= pd.Timestamp(begin_date)) &
                             (raw.index <= pd.Timestamp(end_date))]
            frames.append(pd.concat([before, window]).copy())
        del raw
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, axis=1)


def stock_qfq_closes(
    close: pd.DataFrame, multipliers: pd.DataFrame, *,
    fetch_status: Callable[[List[str], str], pd.DataFrame],
) -> pd.DataFrame:
    """单次乘数按交易日累积并锚定到末日。close 可多含窗口前的报价，供核对前收。"""
    factors = multipliers.copy()
    repeated = factors.ne(1) & factors.eq(factors.shift())
    if repeated.any().any():
        # AD 曾连续两天提供同一除权乘数。成对核实，避免误删真实事件。
        check = repeated | repeated.shift(-1, fill_value=False)
        previous = close.shift().reindex(factors.index)
        invalid = set()
        for day, mask in check.loc[check.any(axis=1)].iterrows():
            codes = mask.index[mask].tolist()
            try:
                status = fetch_status(codes, day.date().isoformat())
                refs = pd.to_numeric(status["PRECLOSE"], errors="coerce").astype(float)
                refs.index = status["MARKET_CODE"].map(_plain_code)
                refs = refs[~refs.index.duplicated(keep=False)].reindex(codes)
            except Exception as exc:
                logger.warning("前收核对失败 %s %s: %s", day.date(), codes, exc)
                invalid.update(codes)
                continue
            for code, ref in refs.items():
                prev = previous.at[day, code]
                if not (ref > 0 and prev > 0 and math.isfinite(ref) and math.isfinite(prev)):
                    invalid.add(code)
                elif math.isclose(ref, prev, abs_tol=0.005):
                    factors.at[day, code] = 1.0
                elif not math.isclose(ref * factors.at[day, code], prev, abs_tol=0.005):
                    invalid.add(code)
        if invalid:
            logger.warning("重复复权因子无法核实，跳过 %s", sorted(invalid))
            factors = factors.drop(columns=list(invalid))

    cumulative = factors.cumprod()
    return close.reindex_like(factors) * cumulative.div(cumulative.iloc[-1])


def build_etf_bars(
    raw: pd.DataFrame, multipliers: pd.Series | None, *, require_open: bool = True,
) -> pd.DataFrame:
    """原始和后复权日线共用日期排序；复权缺失原样保留，交给在线校验或缓存质量标记。"""
    if raw is None or raw.empty:
        raise ValueError("AD 无行情")
    dates = pd.to_datetime(raw["kline_time"], errors="coerce").dt.normalize()
    if dates.isna().any() or dates.duplicated().any():
        raise ValueError("K线日期无效或重复")
    fields = ["high", "low", "close"]
    if require_open or "open" in raw.columns:
        fields.insert(0, "open")
    activity = [field for field in ("volume", "amount") if field in raw.columns]
    out = raw[fields + activity].apply(pd.to_numeric, errors="coerce")
    out.index = pd.DatetimeIndex(dates)
    out = out.sort_index()
    if multipliers is not None:
        factor = multipliers.reindex(out.index).ffill().cumprod()
        adjusted = out[fields].mul(factor, axis=0).add_prefix("hfq_")
        out = out.join(adjusted)
    out.insert(0, "date", out.index.strftime("%Y-%m-%d"))
    return out.reset_index(drop=True)


def fetch_etf_hfq_bars(
    codes: List[str], end_date: str, *, begin_date: str | None = None, include_raw_close: bool = False,
) -> Dict[str, pd.DataFrame]:
    """ETF 供应商后复权 OHLC，默认取最近三年。

    get_adj_factor 给的是事件当日乘数（除权日 1.98，次日回到 1.0），必须按日
    累积相乘再乘原始 OHLC；直接乘当日因子会把除权日算成暴跌。
    缺行情、缺因子或复权价异常的代码不返回，由调用方按失败处理（不补旧价）。
    include_raw_close 保留同源原始收盘，供复权序列锚定至现价单位。
    """
    begin = begin_date or (pd.Timestamp(end_date) - pd.DateOffset(years=3)).strftime('%Y-%m-%d')
    klines = fetch_kline(codes, begin, end_date)
    factors = fetch_adj_factors(codes, begin, end_date)
    factor_columns = {_plain_code(column): column for column in factors.columns}
    bars: Dict[str, pd.DataFrame] = {}
    for code, raw in klines.items():
        column = factor_columns.get(code)
        if column is None:
            continue
        try:
            out = build_etf_bars(raw, factors[column], require_open=False)
        except (KeyError, ValueError) as exc:
            logger.info("AmazingData ETF %s 日线不可用：%s", code, exc)
            continue
        adjusted = out.filter(regex="^hfq_")
        if (adjusted.isna().any().any() or (adjusted <= 0).any().any()
                or (adjusted.hfq_high < adjusted.hfq_low).any()):
            continue
        columns = ["date", *adjusted.columns]
        if include_raw_close:
            columns.append("close")
        bars[code] = out[columns]
    return bars
