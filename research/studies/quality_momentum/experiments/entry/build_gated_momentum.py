"""固定扣非 V1.2 的入榜和交易规则，生成独立的聚宽动量对照脚本。"""
from pathlib import Path

import numpy as np
import pandas as pd

from research.tools.factor_analysis.platform_codegen import definitions

JQ = Path(__file__).resolve().parents[2] / 'jq'
SOURCE = JQ / 'pool_rotation_adjusted_v1_2.py'
TARGET = JQ / 'build' / 'momentum_signal.py'
PRESETS = ('12_1', '6_1', '6_0', 'slope120_r2')
MODES = PRESETS + ('slope120_r',)


def _momentum_signals(prices, momentum_pct, mode):
    """列严格对应基线已通过检查的 valid_codes，末行为下单前最后一个收盘。"""
    signals = pd.DataFrame(index=momentum_pct.index)
    signals['mom_6_1_pct'] = (prices[-22] / prices[-127] - 1.) * 100.
    signals['mom_6_0_pct'] = (prices[-1] / prices[-127] - 1.) * 100.
    window = prices[-120:]
    # 以起点归一化后取对数，平价列严格为零；含截距等权回归。
    y = np.log(window / window[0])
    y -= y.mean(axis=0)
    t = np.arange(120.)
    t -= t.mean()
    xx, xy = t.dot(t), t.dot(y)
    scale = np.sqrt(xx * (y * y).sum(axis=0))
    r = np.divide(xy, scale, out=np.zeros_like(xy), where=scale > 0.)
    signals['slope120'] = xy / xx
    signals['r120'] = np.clip(r, -1., 1.)
    signals['r2_120'] = signals['r120'] ** 2
    if mode == '12_1':
        signals['momentum_input'] = momentum_pct
    elif mode == '6_1':
        signals['momentum_input'] = signals['mom_6_1_pct']
    elif mode == '6_0':
        signals['momentum_input'] = signals['mom_6_0_pct']
    else:
        weight = signals['r2_120'] if mode == 'slope120_r2' else signals['r120']
        signals['momentum_input'] = signals['slope120'] * weight
    return signals


def render(mode='12_1'):
    if mode not in MODES:
        raise ValueError(mode)
    src = SOURCE.read_text(encoding='utf-8')
    start, end = src.index('"""'), src.index('from jqdata import')
    src = src[:start] + '''"""质量动量 · 扣非 V1.2，固定 vol60 < 35% 的动量排名对照。

聚宽日频，2016-01-04 至 2026-09-01，初始资金 100 万元，基准中证 800。
每次只改 MOMENTUM_MODE，导出前缀按模式区分。t 为下单前最后已知收盘日。
12_1：P[t-21]/P[t-252]-1；6_1：P[t-21]/P[t-126]-1；6_0：P[t]/P[t-126]-1。
slope120_r2：截至 t 的 120 个复权收盘取对数，等权回归日斜率乘 R²。
若要复核有符号相关系数，改成 slope120_r；此时负斜率乘负相关也得正分。
各组均取 253 根收盘，只替换动量排名和综合分同分顺序，不增加趋势正负门槛。
入池与持有要求扣非 ROE > 12%、单季扣非为正且同比 > 10%，归母 ROE 仅对照。
decisions 的 momentum_pct 始终为 12-1 涨幅百分数，momentum_input 为实际排序值。
"""
''' + src[end:]
    helper = definitions(Path(__file__), ('_momentum_signals',))
    changes = {
        "OUTPUT_PREFIX = 'quality_momentum_adjusted_v1_2'":
            f"MOMENTUM_MODE = {mode!r}\n"
            f"if MOMENTUM_MODE not in {MODES!r}:\n    raise ValueError(MOMENTUM_MODE)\n"
            "OUTPUT_PREFIX = 'quality_momentum_adjusted_v1_2_mom_' + MOMENTUM_MODE",
        "'ma20_gap', 'decision', 'reason'),":
            "'ma20_gap', 'momentum_mode', 'momentum_input',\n"
            "                  'mom_6_1_pct', 'mom_6_0_pct', 'slope120', 'r120', 'r2_120', 'decision', 'reason'),",
        'def _rank_entries(asof, codes, values):':
            helper + '\n\n\ndef _rank_entries(asof, codes, values):',
        '    financials = values.loc[valid_codes]':
            '    signals = _momentum_signals(prices[:, eligible][:, valid], momentum_pct, MOMENTUM_MODE)\n'
            "    strength = signals['momentum_input']\n"
            '    financials = values.loc[valid_codes]',
        "        'momentum_score': momentum_pct,": "        'momentum_score': strength,",
        '(-momentum_pct.at[code], code)': '(-strength.at[code], code)',
        "    ranks = scores.loc[score_order].to_dict(orient='index')":
            "    ranks = scores.join(signals).loc[score_order].to_dict(orient='index')",
        '            decision, reason)':
            "            MOMENTUM_MODE, ranking.get('momentum_input'),\n"
            "            ranking.get('mom_6_1_pct'), ranking.get('mom_6_0_pct'),\n"
            "            ranking.get('slope120'), ranking.get('r120'), ranking.get('r2_120'),\n"
            "            decision, reason)",
    }
    for before, after in changes.items():
        if src.count(before) != 1:
            raise ValueError(f'请核对 V1.2 基线中的替换位置 {before!r}')
        src = src.replace(before, after)
    compile(src, f'<V1.2 {mode}>', 'exec')
    return src


if __name__ == '__main__':
    TARGET.parent.mkdir(exist_ok=True)
    TARGET.write_text(render(), encoding='utf-8')
    print(TARGET)
