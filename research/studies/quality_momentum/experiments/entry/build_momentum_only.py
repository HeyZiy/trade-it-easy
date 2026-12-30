"""用修正后的扣非 V1.2 生成聚宽单文件，账户代码与现有聚宽脚本均保留。"""
from pathlib import Path

import numpy as np
import pandas as pd

from research.tools.factor_analysis.platform_codegen import definitions, protect_builtins

from .study_momentum_only import DISCOUNTS, RULES, joint_wins

HERE = Path(__file__).resolve().parent
JQ = HERE.parents[1] / 'jq'
SOURCE = JQ / 'pool_rotation_adjusted_v1_2.py'
TARGET = JQ / 'build' / 'pool_rotation_adjusted_v1_2_momentum_only.py'


def _momentum_input(window, momentum_pct, vol, mode):
    """window 列为可评分股票，行从 T-252 到 T-21，T 为最后已知收盘日。"""
    if mode == 'risk':
        returns = window[1:] / window[:-1] - 1.0
        sigma = pd.Series(returns.std(axis=0, ddof=1) * np.sqrt(250) * 100.,
                          index=momentum_pct.index)
        return momentum_pct.div(sigma.where(sigma > 0)).fillna(0.)
    if mode in ('trend', 'joint'):
        trend = momentum_pct.rank()
        for horizon in (126, 63):
            change = 100 * (window[-1] / window[252 - horizon] - 1)
            trend = trend + pd.Series(change, index=trend.index).rank()
        if mode == 'joint':
            return pd.Series(joint_wins(trend.values, vol.values), index=trend.index)
        return trend
    return momentum_pct


def render(mode='scaled'):
    if mode not in RULES[1:]:
        raise ValueError(mode)
    src = SOURCE.read_text(encoding='utf-8')
    start, end = src.index('"""'), src.index('from jqdata import')
    src = src[:start] + '''"""质量动量 · 扣非 V1.2 全榜动量对照，日频，2016-01-04 至 2026-09-01，初始 100 万元。

仅切换 MOMENTUM_MODE。全部模式保留高波股、扣非 ROE 门槛、MA20 与行业限制。
raw 原动量，risk 同期风险调整，trend 三窗口，joint 趋势更强且波动更小的胜出次数。
scaled 低波分位相乘，budget 超过 35% 按方差折扣，zero 达到 35% 将动量分归零。
momentum_pct 始终记录原始长窗口收益，momentum_score 记录实际参与合成的动量分。
输出按模式区分。原有门槛对照仍用 pool_rotation_adjusted_v1_2.py。
"""
''' + src[end:]
    helpers = definitions(HERE / 'study_momentum_only.py', ('joint_wins', 'discount_rank'))
    helpers += '\n\n' + definitions(Path(__file__), ('_momentum_input',))
    helpers = protect_builtins(helpers).replace('_python_builtins.', '_b.')
    replacements = {
        "VOLATILITY_GATE_ON = True":
            f"VOLATILITY_GATE_ON = False\nMOMENTUM_MODE = {mode!r}\n"
            f"if MOMENTUM_MODE not in {RULES[1:]!r}:\n    raise ValueError(MOMENTUM_MODE)",
        "OUTPUT_PREFIX = 'quality_momentum_adjusted_v1_2'":
            "OUTPUT_PREFIX = 'quality_momentum_adjusted_v1_2_nogate_' + MOMENTUM_MODE",
        "def _rank_entries(asof, codes, values):":
            helpers + "\n\n\ndef _rank_entries(asof, codes, values):",
        "    if VOLATILITY_GATE_ON:\n        eligible[valid_vol] = volatility.values < VOLATILITY_MAX\n": "",
        "    financials = values.loc[valid_codes]":
            "    vol = volatility.loc[valid_codes]\n"
            "    strength = _momentum_input(momentum[:, valid], momentum_pct, vol, MOMENTUM_MODE)\n"
            "    financials = values.loc[valid_codes]",
        "        'momentum_score': momentum_pct,": "        'momentum_score': strength,",
        "    weighted_ranks = factor_ranks.mul":
            f"    if MOMENTUM_MODE in {DISCOUNTS!r}:\n"
            "        strength = discount_rank(factor_ranks['momentum_score'], vol, vol.rank(),\n"
            "                                 _b.len(vol), MOMENTUM_MODE, VOLATILITY_MAX)\n"
            "        factor_ranks['momentum_score'] = strength\n"
            "    weighted_ranks = factor_ranks.mul",
        "(-momentum_pct.at[code], code)": "(-strength.at[code], code)",
    }
    for before, after in replacements.items():
        if src.count(before) != 1:
            raise ValueError(f'基线脚本已变化，请核对替换位置 {before!r}')
        src = src.replace(before, after)
    compile(src, str(TARGET), 'exec')
    return src


if __name__ == '__main__':
    TARGET.parent.mkdir(exist_ok=True)
    TARGET.write_text(render(), encoding='utf-8')
    print(TARGET)
