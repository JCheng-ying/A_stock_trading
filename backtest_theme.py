#!/usr/bin/env python3
"""题材短线历史回测 + 权重校准（不需要每天跑，隔几周跑一次就行）。

用法：
    python backtest_theme.py      # 第一次要抓约一年的涨停池和几千只股票的日K，几分钟到十几分钟；
                                  # 数据缓存在 data/backtest.sqlite3，之后只补增量
    python backtest_theme.py --offline   # 不联网，只用缓存按现在的打分规则重算
结论写到 backtest_result.json（generate_site.py 会展示在网页上），逐样本明细在
data/backtest_samples.csv。**不会自动改权重**：看完结论后手动改 config.THEME_SCORE_WEIGHTS。
"""

from __future__ import annotations

import sys

from astock_toolkit import backtest

try:
    sys.stdout.reconfigure(line_buffering=True)
except (AttributeError, ValueError):
    pass


def main():
    r = backtest.run(offline="--offline" in sys.argv)
    o, cal = r["overall"], r["calibration"]
    print(f"\n样本 {r['samples']} 个（{r['range'][0]} ~ {r['range'][1]}，{r['days']}个交易日）")
    print(f"全部涨停股：可买到比例 {o['fill_rate']:.0%}；次日收盘溢价 {o['next_close']}%（需已持有）")
    print(f"  次日开盘买、T+2卖：平均 {o['mean2']}%  中位 {o['median2']}%  胜率 {o['win2']:.0%}  盈亏比 {o['pl2']}")
    print(f"  次日开盘买、T+5卖：平均 {o['mean5']}%  中位 {o['median5']}%  胜率 {o['win5']:.0%}")
    print(f"\n因子 IC（T+2）  训练段 {cal['train_range']}  检验段 {cal['test_range']}")
    for f, v in cal["factors"].items():
        print(f"  {f:6s} 训练 {v['train']['ic']} (t={v['train']['t']})  检验 {v['test']['ic']} (t={v['test']['t']})")
    for name, c in cal["candidates"].items():
        t = c["test"]
        print(f"\n[{name}] {c['weights']}")
        print(f"  检验段：IC {t['ic2']['ic']} (t={t['ic2']['t']})；前20% T+2 {t['top']['mean2']}% 胜率 {t['top']['win2']}；"
              f"后20% {t['bottom']['mean2']}%；全部 {t['all']['mean2']}%")
    print("\n建议采用新权重" if cal["recommend_new"] else "\n不建议换权重（检验段没有明显改善）")


if __name__ == "__main__":
    main()
