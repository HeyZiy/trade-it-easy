"""在项目根目录执行 python -m research.studies.quality_momentum.experiments.lifecycle.build_lifecycle。"""
import ast
from pathlib import Path

from research.tools.factor_analysis.platform_codegen import definitions, protect_builtins

HERE = Path(__file__).resolve().parent
JQ = HERE.parents[1] / 'jq'
BASE = JQ / 'history' / 'pool_rotation_five_factor.py'
TARGET = JQ / 'build' / 'study_lifecycle_jq.py'
FUNCTIONS = (
    '_report_date', '_indexed', '_financials', '_quality', '_annual_report_date',
    '_income_history', '_normalized_pe', '_paused_flags', '_rank_entries',
    '_positive_pe', '_history_filter',
)
CONSTANTS = {
    'ROE_MIN', 'GROWTH_MIN', 'GROWTH_FIELD', 'PE_MAX', 'PB_MAX', 'INCOME_BATCH_SIZE',
    'REVENUE_FIELD', 'PROFIT_FIELD', 'VOLATILITY_MAX', 'VOLATILITY_CLOSES',
    'MOMENTUM_CLOSES', 'SKIP_RECENT_CLOSES', 'TREND_CLOSES', 'RANK_WEIGHTS', 'LIMIT_PAD',
}


def render():
    source = BASE.read_text(encoding='utf-8')
    assignments = {n.targets[0].id: ast.get_source_segment(source, n)
                   for n in ast.parse(source).body
                   if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)}
    constants = '\n'.join(assignments[k] for k in sorted(CONSTANTS))
    core = definitions(BASE, FUNCTIONS)
    # 保留原始筛选和评分函数，只在两处中间量消失前采集研究字段。
    hooks = {
        "    values['growth'] = pd.to_numeric(financial[GROWTH_FIELD]":
            "    values['published'] = pd.to_datetime(financial.pubDate, errors='coerce').where(visible)",
        '    eligible = valid_vol.copy()':
            '    _record_prices(closes, volatility)',
    }
    for anchor, extra in hooks.items():
        if core.count(anchor) != 1:
            raise ValueError('请核对 V0 采集位置 ' + anchor)
        core = core.replace(anchor, extra + '\n' + anchor)
    # 每日全池已经取得相同日期、同一估值表的 TTM PE，避免重复拉取全市场快照。
    for original, replacement in (
        ('def _history_filter(asof, codes, ranks):', 'def _history_filter(asof, codes, ranks, pe):'),
        ('current = _positive_pe(asof.date()).reindex(codes)',
         'current = pe.where(np.isfinite(pe) & pe.gt(0)).reindex(codes)'),
    ):
        if core.count(original) != 1:
            raise ValueError('请核对 V3 的 PE 数据来源 ' + original)
        core = core.replace(original, replacement)
    header = """# -*- coding: utf-8 -*-
# 全池生命周期。日频，不下单。由 build_lifecycle.py 组装，修改源文件后重新生成。
from jqdata import *
from jqfactor import get_factor_values
import builtins as _python_builtins
import builtins as _b
import math as _math
import numpy as np
import pandas as pd

# 连续回测保持 False。分段续跑须从下季度第一个交易日开始，保留上季文件。
RESUME = False
PREFIX = 'qm_pool_v0_'
VOLATILITY_GATE_ON = TREND_GATE_ON = True
RELATIVE_WEIGHT = 0
MONTHLY_PE = {}
"""
    adapter = (HERE / 'lifecycle_adapter.py').read_text(encoding='utf-8')
    return protect_builtins('\n\n'.join((header, constants, core, adapter)))


if __name__ == '__main__':
    TARGET.parent.mkdir(exist_ok=True)
    TARGET.write_text(render(), encoding='utf-8')
    print(TARGET)
