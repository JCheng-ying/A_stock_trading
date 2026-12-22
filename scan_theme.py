#!/usr/bin/env python3
"""第三个股票池："题材短线"数据采集入口，跟 daily_scan.py / scan_volume_surge.py 完全独立。

做的事：把东方财富的涨停池、炸板池、跌停池、昨日涨停池按交易日存进本地数据库（原始
数据，阶段/警示/综合分都是 generate_site.py 生成网页时按 config.THEME_* 现算的），
再给最新交易日涨停的股票补一份历史行情缓存（网页点开K线弹窗要用）。

涨停池接口只能回溯最近大约两周的交易日，更早的日期返回空——所以历史只能靠每天跑一次
慢慢累积；第一次跑会自动回填能回溯到的所有日子（最多回看 --days 个日历日）。
已经存过且数据完整的日子默认跳过，只重取"最新交易日"（盘后数据才完整，重跑覆盖）和
上次没取全的日子（比如跌停池当时超时了）。

用法：
    python scan_theme.py               # 日常：补齐缺失的日子 + 刷新最新交易日
    python scan_theme.py --days 30     # 回看更久的日历日（接口本身只给约两周，再长也没用）
    python scan_theme.py --force       # 回看窗口内的日子全部重取
    python scan_theme.py --no-history  # 不补涨停股的历史行情缓存（快速测试用）
    python scan_theme.py --no-lhb      # 不取龙虎榜
    python scan_theme.py --no-risk     # 不查风险项
    python scan_theme.py --no-long     # 不抓大周期（月/季/年线）数据
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import check_book_value
from astock_toolkit import bottom_pattern_scanner as bps, config, concurrency, data_source as ds, db
from astock_toolkit import long_cycle as lc, theme_scanner as ts

try:
    sys.stdout.reconfigure(line_buffering=True)
except (AttributeError, ValueError):
    pass


def _ensure_history(item) -> int:
    """必须是模块顶层函数（多进程要 pickle）。item=(代码, 截止日期YYYYMMDD)。把这只股票的
    历史行情补进 price_cache——截止日期用最新交易日（北京时间），不用本机日期。"""
    code, end_date = item
    return len(bps._get_history_with_cache(code, end_date=end_date))


def _fetch_seats_one(item):
    date, code = item
    seats = ds.get_lhb_seats(code, date.replace("-", ""), config.THEME_KNOWN_SEATS)
    if seats is None:
        return None
    db.set_lhb_seats(date, code, seats)
    return True


def fetch_lhb():
    """龙虎榜：整段日期的榜单一次取完（上榜后N日涨幅会随时间补全，所以每次都整段刷新），
    再给"当天涨停、且上了榜"的股票取席位明细（买卖前五席位，只取一次）。
    当天的榜单一般傍晚才发布，运行得太早取不到是正常的，下次运行会补上。
    """
    from concurrent.futures import ThreadPoolExecutor

    sent_dates = [r["date"] for r in db.list_sentiment(30)]
    board = ds.get_lhb_board(sent_dates[0].replace("-", ""), sent_dates[-1].replace("-", ""))
    if not board:
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] ⚠️ 龙虎榜榜单没取到（可能还没发布，或接口挂了），本次跳过。{ds.LAST_ERROR or ''}")
        return
    db.upsert_lhb_board(board)
    have_days = sorted({r["date"] for r in board})
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 龙虎榜：{len(board)} 条上榜记录，覆盖 {len(have_days)} 个交易日"
          + ("" if sent_dates[-1] in have_days else f"（最新交易日 {sent_dates[-1]} 的榜单还没发布）"))
    zt_pairs = [(r["date"], r["code"]) for r in db.list_zt(sent_dates)]
    todo = db.list_lhb_seats_todo(zt_pairs)
    if todo:
        print(f"    其中 {len(todo)} 只是当天涨停又上榜的，取席位明细...")
        with ThreadPoolExecutor(max_workers=4) as ex:
            ok = sum(1 for r in ex.map(_fetch_seats_one, todo) if r)
        print(f"    席位明细取到 {ok}/{len(todo)}（没取到的下次运行自动补）。")


def fetch_risk(latest_date: str, workers: int):
    """最新交易日涨停股的风险项：近N天公告标题关键词 + 未来N天解禁 + 每股净资产（财报缓存，
    只查还没查过的，顺带让K线弹窗的基本面面板对这些股票也有数据）。
    """
    from concurrent.futures import ThreadPoolExecutor

    codes = [r["code"] for r in db.list_zt([latest_date])]
    day = datetime.strptime(latest_date, "%Y-%m-%d")
    since = (day - timedelta(days=config.THEME_RISK_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    unlock = ds.get_unlock_map((day + timedelta(days=1)).strftime("%Y%m%d"),
                               (day + timedelta(days=config.THEME_UNLOCK_AHEAD_DAYS)).strftime("%Y%m%d"))
    if unlock is None:
        print(f"    ⚠️ 解禁数据没取到，本次风险项不含解禁。{ds.LAST_ERROR or ''}")
    with ThreadPoolExecutor(max_workers=6) as ex:
        anns = dict(zip(codes, ex.map(ds.get_announcements, codes)))
    ok = 0
    for code in codes:
        if anns[code] is None:
            continue
        flags = ts.risk_flags_from(anns[code], (unlock or {}).get(code, []), since)
        db.save_theme_risk(latest_date, code, json.dumps(flags, ensure_ascii=False))
        ok += 1
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 风险项：查到 {ok}/{len(codes)} 只的公告。")

    cached = db.get_all_book_value_cache()
    todo = [c for c in codes if c not in cached or cached[c]["book_value_per_share"] is None]
    if todo:
        print(f"    补查 {len(todo)} 只的财报（每股净资产）...")
        got = concurrency.run_concurrent(todo, check_book_value._fetch_one_fundamental,
                                         max_workers=min(4, workers))
        print(f"    财报查到 {len(got)}/{len(todo)}（查不到的下次补）。")


def main():
    parser = argparse.ArgumentParser(description="题材短线：涨停池/情绪数据采集")
    parser.add_argument("--days", type=int, default=16, help="往回看多少个日历日（默认16）")
    parser.add_argument("--force", action="store_true", help="回看窗口内的日子全部重新取")
    parser.add_argument("--no-history", action="store_true", help="不补涨停股的历史行情缓存")
    parser.add_argument("--no-lhb", action="store_true", help="不取龙虎榜")
    parser.add_argument("--no-risk", action="store_true", help="不查风险项（公告/解禁/净资产）")
    parser.add_argument("--no-long", action="store_true", help="不抓大周期（月/季/年线）数据")
    parser.add_argument("--workers", type=int, default=8, help="补历史行情的并发进程数（默认8）")
    args = parser.parse_args()

    db.init_db()
    t0 = time.time()
    # 按北京时间算"今天"：定时任务在加州早上6点跑，那时北京已经是当天晚上9点，当天盘后数据已出。
    # 还没收盘（含盘后数据整理，取15:30）时，今天的涨停池是盘中的半截数据，不能当成当天
    # 结果存下来——这种情况从昨天开始往回看。
    now_cn = datetime.now(ZoneInfo("Asia/Shanghai"))
    today = now_cn.date() if (now_cn.hour, now_cn.minute) >= (15, 30) else now_cn.date() - timedelta(days=1)
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 题材短线采集：最近可用的收盘日期上限 {today}，回看 {args.days} 个日历日。")

    index_ctx = ds.get_index_context()
    amount_today = ds.get_market_amount_today()
    if not index_ctx:
        print("    ⚠️ 指数数据没取到，情绪面板里的指数项会留空。")

    stored = 0
    newest_weekday = next(today - timedelta(days=i) for i in range(7) if (today - timedelta(days=i)).weekday() < 5)
    saved = [r["date"] for r in db.list_sentiment(1)]
    for back in range(args.days):
        d = today - timedelta(days=back)
        if d.weekday() >= 5:
            continue
        iso = d.isoformat()
        existing = db.get_theme_day_status(iso)
        complete = existing and existing["dt_count"] is not None and existing["zb_count"] is not None
        # 完整的旧日子跳过；最新的那一天总是重取（盘后数据可能还在更新）
        if complete and not args.force and d != newest_weekday and iso not in saved:
            continue
        pools = ds.get_theme_pools(d.strftime("%Y%m%d"))
        if pools is None:
            # 节假日 / 超出接口能回溯的范围 / 接口超时。已经存过的数据不受影响。
            if d == newest_weekday:
                print(f"    ⚠️ {iso} 的涨停池没取到（节假日，或接口超时——超时的话稍后重跑一次）。{ds.LAST_ERROR or ''}")
            continue
        sent = ts.sentiment_from_pools(pools)
        sent.update(index_ctx.get(iso, {}))
        if amount_today and amount_today[0] == iso:
            sent["market_amount_yi"] = amount_today[1]
        zt_rows = ts.zt_rows_from_df(pools["zt"])
        vr = ds.get_vol_ratio_map_via_tencent([r["code"] for r in zt_rows], iso)
        for r in zt_rows:
            r["vol_ratio"] = vr.get(r["code"])
        db.save_theme_day(iso, zt_rows,
                          ts.zb_rows_from_df(pools["zb"]) if pools["zb"] is not None else None, sent)
        stored += 1
        miss = [n for n, k in (("炸板池", "zb"), ("跌停池", "dt"), ("昨日涨停池", "prev")) if pools[k] is None]
        print(f"    {iso}: 涨停{sent['zt_count']} 炸板{sent['zb_count']} 跌停{sent['dt_count']}"
              + (f"  ⚠️ {'/'.join(miss)}没取到（保留原有数据，下次运行会补）" if miss else ""))

    latest = [r["date"] for r in db.list_sentiment(1)]
    if not latest:
        print("❌ 回看窗口内一个有数据的交易日都没取到，请检查网络。最近内部错误：", ds.LAST_ERROR)
        sys.exit(1)
    latest_date = latest[0]

    # 概念题材（涨停原因）：最新交易日每次都刷新，之前缺的日子补上
    for d in sorted(set(db.list_theme_dates_without_reason()) | {latest_date}):
        reasons = ds.get_limit_up_reasons(d.replace("-", ""))
        if reasons is None:
            print(f"    ⚠️ {d} 的涨停原因没取到（同花顺接口），这天暂时只能按行业看题材。")
            continue
        db.set_zt_reasons(d, reasons)

    if not args.no_history:
        codes = [r["code"] for r in db.list_zt([latest_date])]
        todo = [c for c in codes if (db.get_last_cached_date(c) or "") < latest_date]
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 最新交易日 {latest_date} 涨停 {len(codes)} 只，"
              f"其中 {len(todo)} 只需要补历史行情缓存（K线弹窗要用）...")
        if todo:
            concurrency.run_concurrent([(c, latest_date.replace("-", "")) for c in todo], _ensure_history,
                                   max_workers=args.workers)

    if not args.no_long:
        codes = [r["code"] for r in db.list_zt([latest_date])]
        failed = lc.refresh(codes, 20, workers=min(6, args.workers))
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 大周期月线：{len(codes) - failed}/{len(codes)} 只可用。")

    if not args.no_lhb:
        fetch_lhb()

    if not args.no_risk:
        fetch_risk(latest_date, args.workers)

    db.set_setting("last_theme_scan_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    db.set_setting("last_theme_date", latest_date)
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 完成：本次写入 {stored} 个交易日，最新交易日 {latest_date}，"
          f"用时 {time.time() - t0:.0f}s。记得跑 python generate_site.py 重新生成网页。")


if __name__ == "__main__":
    main()
