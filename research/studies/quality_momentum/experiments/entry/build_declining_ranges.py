"""从扣非 V1.2 基线生成独立的聚宽新仓门槛对照，保留原版及原导出。"""
from pathlib import Path

from research.tools.factor_analysis.platform_codegen import definitions, protect_builtins

HERE = Path(__file__).resolve().parent
JQ = HERE.parents[1] / 'jq'
SOURCE = JQ / 'pool_rotation_adjusted_v1_2.py'
TARGET = JQ / 'build' / 'pool_rotation_adjusted_v1_2_declining_ranges.py'


def render():
    src = SOURCE.read_text(encoding='utf-8')
    helper = definitions(HERE / 'study_declining_ranges.py', ('declining_ranges',))
    if not helper:
        raise ValueError('未找到连续下移的判断函数')
    helper = protect_builtins(helper).replace('_python_builtins.', '_b.')
    replacements = {
        '扣非 ROE_TTM＋单季扣非同比 V1.2 · 在 V1.1 基础上仅替换 ROE 口径。':
            '扣非 V1.2 · 连续三段高低点下移时跳过新仓。\n'
            '截至上一交易日取 60 个复权收盘，连续分成三段各 20 日。最高、最低收盘均严格逐段下降才跳过。\n'
            '五因子评分不变，排名后与 MA20 一起检查，继续全榜顺延。旧仓仍只按持有资格退出。\n'
            '默认保留 35% 门槛。若关闭 VOLATILITY_GATE_ON，对照结果使用独立的 novol 前缀。',
        "OUTPUT_PREFIX = 'quality_momentum_adjusted_v1_2'":
            "OUTPUT_PREFIX = 'quality_momentum_adjusted_v1_2_declining_ranges'\n"
            "if not VOLATILITY_GATE_ON:\n    OUTPUT_PREFIX += '_novol'",
        " 'ma20_gap', 'decision', 'reason'),":
            " 'ma20_gap', 'range_down',\n"
            "                  'high1', 'high2', 'high3', 'low1', 'low2', 'low3', 'decision', 'reason'),",
        'def _rank_entries(asof, codes, values):':
            helper + '\n\n\ndef _rank_entries(asof, codes, values):',
        "    return entries, ranks":
            "    windows = prices[-60:, closes.columns.get_indexer(score_order)].T\n"
            "    down, highs, lows = declining_ranges(windows)\n"
            "    for i, code in _b.enumerate(score_order):\n"
            "        ranks[code].update(range_down=_b.bool(down[i]),\n"
            "                           high1=highs[i, 0], high2=highs[i, 1], high3=highs[i, 2],\n"
            "                           low1=lows[i, 0], low2=lows[i, 1], low3=lows[i, 2])\n"
            "    return [code for code in entries if not ranks[code]['range_down']], ranks",
        "            decision, reason = 'skip', 'ma20'":
            "            decision, reason = 'skip', 'ma20'\n"
            "        elif ranking['range_down']:\n"
            "            decision, reason = 'skip', 'declining_ranges'",
        "            decision, reason)":
            "            ranking.get('range_down'), ranking.get('high1'), ranking.get('high2'),\n"
            "            ranking.get('high3'), ranking.get('low1'), ranking.get('low2'), ranking.get('low3'),\n"
            "            decision, reason)",
        '[QM] READY adjusted V1.2': '[QM] READY adjusted V1.2 declining_ranges',
    }
    for before, after in replacements.items():
        if src.count(before) != 1:
            raise ValueError(f'请核对基线脚本中的替换位置 {before!r}')
        src = src.replace(before, after)
    compile(src, str(TARGET), 'exec')
    return src


if __name__ == '__main__':
    TARGET.parent.mkdir(exist_ok=True)
    TARGET.write_text(render(), encoding='utf-8')
    print(TARGET)
