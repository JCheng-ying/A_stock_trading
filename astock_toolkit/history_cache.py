"""price_cache 的增量更新（两个股票池和题材短线共用）。

前复权价的特点：股票每除权除息一次，之前所有日期的价格都会跟着变。只把新K线接在旧缓存
后面的话，衔接处就是一个假暴跌。所以每次增量拉取都带上一根已缓存的K线对一下收盘价，
对不上说明复权基准变了（或缓存本身有问题），整只重新拉取覆盖。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd

from . import config, data_source as ds, db

_PRICE_TOLERANCE = 0.011  # 两个数据源各自四舍五入到分，差1分以内算一致


def _base_changed(anchor: dict, rows: list[dict]) -> bool:
    close = next((r["close"] for r in rows if r["date"] == anchor["date"]), None)
    if close is None or anchor["close"] is None:
        return True  # 没法核对，按不一致处理
    return abs(float(close) - anchor["close"]) > _PRICE_TOLERANCE


def _fetch_rows(code: str, start_date: str, end_date: str) -> list[dict]:
    df = ds.get_daily_history(code, start_date, end_date)
    return [] if df.empty else df.dropna(subset=["date"]).to_dict("records")


def get_history_with_cache(code: str, days: int = config.HISTORY_FETCH_DAYS,
                           end_date: str | None = None) -> pd.DataFrame:
    """带本地缓存的历史行情获取：已缓存过的股票只增量拉取最新部分。
    end_date（YYYYMMDD）默认取本机今天；本机不在北京时间时（比如加州）如果要拿"北京时间
    今天"的K线，需要显式传——否则会比北京时间晚一天、拿不到最新那根。"""
    end_date = end_date or datetime.now().strftime("%Y%m%d")
    full_start = (datetime.now() - timedelta(days=int(days * 1.6))).strftime("%Y%m%d")
    cached = db.get_cached_history(code)
    # 核对用倒数第二根：最后一根可能是盘中抓的、当天还没走完。
    anchor = cached[-2] if len(cached) >= 2 else None
    incremental = anchor is not None and len(cached) >= days

    rows = _fetch_rows(code, anchor["date"].replace("-", "") if incremental else full_start, end_date)
    if rows:
        if anchor and anchor["date"].replace("-", "") <= end_date and _base_changed(anchor, rows):
            full = _fetch_rows(code, min(full_start, cached[0]["date"].replace("-", "")), end_date)
            # 重拉失败或比增量那次还旧就保留原缓存，宁可暂时旧一点也不能把两种基准拼在一起。
            if full and max(r["date"] for r in full) >= max(r["date"] for r in rows):
                db.replace_history_rows(code, full)
        else:
            if incremental:  # 核对过的那根不重写：新浪路径下它是本段第一行，pct_chg 是 NaN
                rows = [r for r in rows if r["date"] > anchor["date"]]
            db.save_history_rows(code, rows)

    all_rows = db.get_cached_history(code)
    if not all_rows:
        return pd.DataFrame()
    hist = pd.DataFrame(all_rows).sort_values("date").reset_index(drop=True)
    # 踩过的坑：增量拉取时，每次新拉的那一小段自己算 pct_chg 会在"衔接处"因为缺
    # 前一天的参考价而算出 NaN（新浪降级路径是本地 close.pct_change() 算的，第一行
    # 必然是 NaN），存库时又是按(code,date) upsert，这个 NaN 会覆盖掉衔接那天之前
    # 已经算对的 pct_chg。后果很隐蔽：detect_bottom_reversal_signal 里"此前N个交易
    # 日没涨停过"的检查用了 dropna()，衔接那天哪怕真涨停了也会因为 pct_chg 是 NaN
    # 被直接漏检，导致"二板"被错判成"首板"（实测真实出现过：000635/600830/603978
    # 三只票就是这么混进观察池的，涨停日期都刚好卡在某次增量拉取的衔接处）。这里
    # 统一按合并后连续的收盘价序列重新算一遍 pct_chg，不再信任每次抓取时自己算的
    # 那一段，从根上避免衔接处的 NaN。
    hist["pct_chg"] = hist["close"].pct_change() * 100
    return hist.tail(days + 10).reset_index(drop=True)
