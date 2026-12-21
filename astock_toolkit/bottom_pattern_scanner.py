"""核心战法：底部首板 -> 观察池 -> 回调买点。

"底部首板"的定义（按最新说法，只有两条）：
  1. 此前30个交易日内没有涨停过（首板，排除连板/接力）。
  2. 涨停当日收盘价，没有超过此前30个交易日平均收盘价的 MA_PRICE_MAX_RATIO 倍
     （判断是否处于底部；不看地量、不看均线是否走平钝化）。
  3. 重点关注：第一个涨停板后的5个交易日左右，回调5%左右的股票——对这些股票额外
     标注 MACD 是否确认（近30日内金叉，且金叉后 DIF-DEA 持续向上发散，见 macd.py）。
  4. 结合股票所属板块的热门度（由 daily_scan.py 在扫描时一并抓取）。

范围：沪深主板 + 创业板 + 科创板，不含北交所（见 data_source.get_a_share_universe）。

本模块提供：
  1. detect_bottom_reversal_signal —— 对单只股票最新一根K线做信号识别
  2. scan_universe_for_new_setups  —— 批量扫描一批股票，命中的自动写入观察池
  3. refresh_pullback_signals      —— 检查观察池里的股票是否已到回调买点、是否已过期，
                                       并给进入买点区间的股票标注 MACD 确认情况

本模块不含任何交互式按钮/人工触发逻辑——统一由 daily_scan.py 每天调用一次，
app.py 只负责只读展示最近一次扫描的结果。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd

from . import concurrency, config, data_source as ds, db, macd


def _get_history_with_cache(code: str, days: int = config.HISTORY_FETCH_DAYS,
                            end_date: str | None = None) -> pd.DataFrame:
    """带本地缓存的历史行情获取：已缓存过的股票只增量拉取最新部分。
    end_date（YYYYMMDD）默认取本机今天；本机不在北京时间时（比如加州）如果要拿"北京时间
    今天"的K线，需要显式传——否则会比北京时间晚一天、拿不到最新那根。"""
    last_cached = db.get_last_cached_date(code)
    end_date = end_date or datetime.now().strftime("%Y%m%d")
    cached_rows = db.get_cached_history(code) if last_cached else []

    if last_cached and len(cached_rows) >= days:
        fetch_start = last_cached.replace("-", "")
    else:
        fetch_start = (datetime.now() - timedelta(days=int(days * 1.6))).strftime("%Y%m%d")

    new_df = ds.get_daily_history(code, fetch_start, end_date)
    if not new_df.empty:
        rows = new_df.dropna(subset=["date"]).to_dict("records")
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


def detect_bottom_reversal_signal(hist: pd.DataFrame, code: str) -> dict | None:
    """对给定历史行情（按日期升序，最新一行为待检测日）判断是否命中"底部首板"信号。

    命中条件（同时满足）：
      1. 最新一日涨停（按板块阈值：主板9.5%/创业科创19.5%，留误差空间）
      2. 是"第一个涨停板"：此前 FIRST_LIMIT_UP_LOOKBACK_DAYS 个交易日内没有出现过涨停
         （避免选到连板/接力，只要底部区域启动的首板）
      3. 涨停当日收盘价，没有超过此前 MA_PRICE_WINDOW 个交易日平均收盘价的
         MA_PRICE_MAX_RATIO 倍（用这一条判断"底部"，不看地量、不看均线是否走平——
         按最新的定义简化掉了）
    """
    df = hist.dropna(subset=["close"]).reset_index(drop=True)
    n = len(df)
    lookback_needed = max(config.FIRST_LIMIT_UP_LOOKBACK_DAYS, config.MA_PRICE_WINDOW)
    if n < lookback_needed + 1:
        return None

    today = df.iloc[-1]
    limit_up_pct = ds.limit_up_threshold_for(code)
    if pd.isna(today["pct_chg"]) or today["pct_chg"] < limit_up_pct:
        return None

    pre = df.iloc[:-1]
    if len(pre) < lookback_needed:
        return None

    # 1) 首板：此前一段时间内没有涨停过，排除连板/接力
    first_board_window = pre.tail(config.FIRST_LIMIT_UP_LOOKBACK_DAYS)
    prior_pct = first_board_window["pct_chg"].dropna()
    if (prior_pct >= limit_up_pct).any():
        return None

    # 2) 涨停当日收盘价不超过此前30个交易日平均收盘价的 MA_PRICE_MAX_RATIO 倍
    #    （用涨停之前的价格算均价，不把当天这根涨停自己算进去，否则均价会被当天的
    #    涨幅拉高，条件失去意义）
    price_window = pre.tail(config.MA_PRICE_WINDOW)["close"].dropna()
    if len(price_window) < config.MA_PRICE_WINDOW:
        return None
    avg_price = float(price_window.mean())
    trigger_close = float(today["close"])
    if trigger_close > avg_price * config.MA_PRICE_MAX_RATIO:
        return None

    return {
        "code": code,
        "trigger_date": str(today["date"]),
        "trigger_price": trigger_close,
        "avg_price_30d": round(avg_price, 2),
    }


def _scan_one_new_setup(item: dict) -> dict | None:
    """必须是模块顶层函数（不能是闭包）——多进程要靠 pickle 把它传给子进程。"""
    code, name = item["code"], item["name"]
    try:
        hist = _get_history_with_cache(code)
        if hist.empty:
            return None
        sig = detect_bottom_reversal_signal(hist, code)
        if not sig:
            return None
        sig["name"] = name
        db.upsert_watchlist(
            code=code,
            name=name,
            source="bottom_reversal",
            trigger_date=sig["trigger_date"],
            trigger_price=sig["trigger_price"],
            post_high=sig["trigger_price"],
            status="watching",
            note=(
                f"底部首板：此前{config.FIRST_LIMIT_UP_LOOKBACK_DAYS}个交易日无涨停，"
                f"涨停价{sig['trigger_price']:.2f}未超过此前{config.MA_PRICE_WINDOW}日"
                f"均价{sig['avg_price_30d']:.2f}的{config.MA_PRICE_MAX_RATIO:.1f}倍"
            ),
        )
        return sig
    except Exception as e:  # noqa: BLE001
        ds._record_error(e, f"scan_universe({code})")
        return None


def scan_universe_for_new_setups(codes: list[dict], progress_cb=None, max_workers: int = 8) -> list[dict]:
    """批量扫描，codes: [{code, name}, ...]。命中的股票自动 upsert 进观察池。

    注意：全市场（约5000只）逐只拉历史行情较慢（受限于数据源限速），建议先用较小的
    候选池（如沪深300/中证500/自选池）做日常扫描，全市场扫描适合收盘后跑一次。
    max_workers>1 用多进程并发拉历史行情（瓶颈在网络I/O，不是CPU；用多进程而不是
    多线程见 concurrency.py 顶部注释——新浪历史行情降级路径内部的V8引擎不是线程
    安全的，多线程并发会直接把整个进程崩掉）。
    """
    return concurrency.run_concurrent(codes, _scan_one_new_setup, max_workers=max_workers, progress_cb=progress_cb)


def _scan_one_recent_limit_up(group_item) -> dict | None:
    """必须是模块顶层函数（不能是闭包）——多进程要靠 pickle 把它传给子进程。
    group_item: (code, group_df)，group_df 是该代码在窗口内所有涨停记录。
    """
    code, group = group_item
    name = group["name"].iloc[0]
    try:
        hist = _get_history_with_cache(code)
        if hist.empty:
            return None
        for _, row in group.sort_values("trigger_date").iterrows():
            truncated = hist[hist["date"] <= row["trigger_date"]]
            if truncated.empty:
                continue
            sig = detect_bottom_reversal_signal(truncated, code)
            if sig:
                sig["name"] = name
                db.upsert_watchlist(
                    code=code,
                    name=name,
                    source="bottom_reversal",
                    trigger_date=sig["trigger_date"],
                    trigger_price=sig["trigger_price"],
                    post_high=sig["trigger_price"],
                    status="watching",
                    note=(
                        f"底部首板：此前{config.FIRST_LIMIT_UP_LOOKBACK_DAYS}个交易日无涨停，"
                        f"涨停价{sig['trigger_price']:.2f}未超过此前{config.MA_PRICE_WINDOW}日"
                        f"均价{sig['avg_price_30d']:.2f}的{config.MA_PRICE_MAX_RATIO:.1f}倍"
                    ),
                )
                industry = row.get("industry")
                if industry:
                    db.update_watchlist_board(code, sig["trigger_date"], industry, None)
                return sig  # 该代码在窗口内命中一次首板即可，不用再测它后续的连板日
        return None
    except Exception as e:  # noqa: BLE001
        ds._record_error(e, f"scan_recent_limit_up_pool({code})")
        return None


def scan_recent_limit_up_pool(trading_days: int = 7, progress_cb=None, max_workers: int = 8) -> list[dict]:
    """快速方案（默认用这个）：先用 data_source.get_recent_limit_up_candidates 拿到
    "近N个交易日涨停过的股票"这个很小的候选名单（东方财富涨停股池接口直接给，不用
    自己逐只拉历史去判断涨没涨停），再只对这一小撮候选股做完整的首板/地量/钝化/
    相对低位历史校验——比 scan_universe_for_new_setups 全市场扫描快得多。

    注意：涨停股池接口本身不含 ST 和科创板股票（东方财富的限制，非本工具限制）。
    如果某只股票在窗口内涨停了不止一次（连板），会对它在窗口内的每个涨停日分别校验，
    命中即为真正的"首板日"（更早的涨停会被 detect_bottom_reversal_signal 里的
    "首板"校验自然排除，不需要在这里手工去重）。max_workers>1 用多进程并发拉历史行情。
    """
    pool = ds.get_recent_limit_up_candidates(trading_days=trading_days)
    if pool.empty:
        return []

    grouped = list(pool.groupby("code"))
    return concurrency.run_concurrent(grouped, _scan_one_recent_limit_up, max_workers=max_workers,
                                       progress_cb=progress_cb)


def _refresh_one_pullback(item: dict) -> dict | None:
    """必须是模块顶层函数（不能是闭包）——多进程要靠 pickle 把它传给子进程。

    "回踩"的基准是涨停当天的价位（trigger_price），不是后续如果股票继续上涨创出的
    新高——比如涨停是90到100，回踩指的是回到93-97这个区间，不是从后面涨出来的更高
    价位往下算回调。只有真正状态发生转换（进入买点区间/观察期结束）才返回结果给
    调用方汇总打印，"继续观察中"这种情况仍然会更新数据库（刷新备注），但不计入返回值
    （跟原来顺序执行版本的行为保持一致）。
    """
    code = item["code"]
    hist = _get_history_with_cache(code)
    if hist.empty:
        return None
    trigger_date = item["trigger_date"]
    trigger_price = float(item["trigger_price"])
    post = hist[hist["date"] > trigger_date]
    if post.empty:
        return None

    post_high = max(float(item["post_high"] or trigger_price), float(post["close"].max()))
    latest = post.iloc[-1]
    days_since = len(post)
    pullback_pct = (trigger_price - float(latest["close"])) / trigger_price * 100 if trigger_price else 0.0

    if config.PULLBACK_MIN_PCT <= pullback_pct <= config.PULLBACK_MAX_PCT:
        note = (f"{latest['date']} 较涨停价{trigger_price:.2f}回踩{pullback_pct:.1f}%，"
                f"进入{config.PULLBACK_MIN_PCT:.0f}%-{config.PULLBACK_MAX_PCT:.0f}%买点区间")
        db.update_watchlist_status(code, trigger_date, "buy_signal", post_high=post_high, note=note)

        # 进入买点区间的股票，额外标注一下 MACD 确认情况（近30日是否金叉+向上发散）。
        # 只是标注，不影响这里已经判定的 buy_signal 状态本身。
        try:
            macd_result = macd.check_macd_confirmation(hist)
        except Exception as e:  # noqa: BLE001
            ds._record_error(e, f"check_macd_confirmation({code})")
            macd_result = {"confirmed": False, "detail": "MACD计算出错"}
        db.update_watchlist_macd(code, trigger_date, macd_result["confirmed"], macd_result["detail"])

        return {**item, "status": "buy_signal", "pullback_pct": round(pullback_pct, 1),
                "post_high": post_high, "note": note,
                "macd_confirmed": macd_result["confirmed"], "macd_note": macd_result["detail"]}
    elif days_since > config.PULLBACK_WINDOW_DAYS:
        note = (f"涨停后已{days_since}个交易日，未出现"
                f"{config.PULLBACK_MIN_PCT:.0f}%-{config.PULLBACK_MAX_PCT:.0f}%回调，观察期结束")
        db.update_watchlist_status(code, trigger_date, "expired", post_high=post_high, note=note)
        return {**item, "status": "expired", "pullback_pct": round(pullback_pct, 1),
                "post_high": post_high, "note": note}
    else:
        note = (f"{latest['date']} 较涨停价{trigger_price:.2f}"
                f"{'回踩' if pullback_pct >= 0 else '偏高'}{abs(pullback_pct):.1f}%，"
                f"未进入{config.PULLBACK_MIN_PCT:.0f}%-{config.PULLBACK_MAX_PCT:.0f}%买点区间"
                f"（涨停后第{days_since}个交易日）")
        db.update_watchlist_status(code, trigger_date, "watching", post_high=post_high, note=note)
        return None


def refresh_pullback_signals(max_workers: int = 8) -> list[dict]:
    """检查观察池中 status='watching' 的股票：

    - 若相对"涨停价位"本身回踩了 PULLBACK_MIN_PCT~PULLBACK_MAX_PCT，标记为 'buy_signal'
      （买点区间）。
    - 若超过 PULLBACK_WINDOW_DAYS 个交易日仍未回踩到位，标记为 'expired'（观察期结束）
    - 否则更新 post_high 和备注（仅作展示用的参考信息，不参与买点判断）后继续保持
      'watching'

    max_workers>1 用多进程并发拉历史行情（原因见 concurrency.py 顶部注释：新浪历史
    行情降级路径用了不是线程安全的V8引擎，只能用多进程不能用多线程）。
    """
    watching = db.list_watchlist(status="watching")
    return concurrency.run_concurrent(watching, _refresh_one_pullback, max_workers=max_workers)
