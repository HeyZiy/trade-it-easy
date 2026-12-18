"""聚宽回测脚本的沙箱兼容守卫。

平台坑（沙箱旧版 pandas）：按“含 initialize(context)”自动发现
research/studies 下所有回测脚本，禁止使用旧版 pandas 没有的
DataFrame.to_numpy 等新 API。建池研究模块等独立测试见对应文件。
"""

import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def jq_backtest_scripts():
    """发现所有“贴进聚宽回测沙箱”的脚本：research/studies 下含 initialize(context) 的 py。

    判定依据（2026-11 核对）：本地 runner 没有 initialize，用的是本机新版
    pandas，可以 to_numpy/ffill；只有回测脚本才进 jqcore 沙箱。新回测脚本
    落盘后自动纳入，无需逐个写测试。
    """
    return sorted(p for p in (ROOT / 'research/studies').rglob('*.py')
                  if 'def initialize(context)' in p.read_text(encoding='utf-8'))


def test_no_pandas_modern_api_in_jq_scripts():
    """聚宽沙箱 pandas 旧版：所有回测脚本禁用 DataFrame.to_numpy 等新 API。

    真事故：2024-01-02 的中期动量脚本崩于 to_numpy，而池重建/评分恰好没用
    它，首日建仓才暴露。守卫按脚本特征自动覆盖，不依赖具体文件清单。
    """
    assert jq_backtest_scripts(), '发现器失效：research/studies 下应至少有一个回测脚本'
    offenders = []
    for path in jq_backtest_scripts():
        text = path.read_text(encoding='utf-8')
        # 旧版 pandas 真正缺失的是 to_numpy（0.24+）；values 全版本可用。
        # ffill/bfill 是古董 API，沙箱有，不列入。
        if re.search(r'\.to_numpy\(', text):
            offenders.append(path.name)
    assert not offenders, '聚宽回测脚本使用了旧版 pandas 没有的 DataFrame.to_numpy: %s' % offenders


def test_no_pandas_stable_sort_kind_in_jq_scripts():
    """聚宽沙箱 pandas 0.23 仅认 mergesort，不认 kind='stable'。"""
    offenders = []
    for path in jq_backtest_scripts():
        text = path.read_text(encoding='utf-8')
        if re.search(r"kind\s*=\s*['\"]stable['\"]", text):
            offenders.append(path.name)
    assert not offenders, "聚宽回测脚本使用了旧版 pandas 不支持的 kind='stable': %s" % offenders