"""第三个股票池"题材短线"：把每日涨停池/炸板池/跌停池/昨日涨停池存成按日累积的
原始数据（scan_theme.py 负责拉取和落库），再在生成网页时按 config 里的阈值现算出
派生指标——这样以后调阈值，历史每一天的阶段/警示都会跟着重算，不用重新抓数据。

分三层（对应页面上从上到下的三块）：
  1. 情绪：全市场涨停/跌停/炸板率/最高连板/昨日涨停今日溢价/指数趋势 -> 阶段 + 警示标签。
     情绪对同一天所有股票都一样，所以它只做"闸门/提示"，不参与个股打分。
  2. 题材：按涨停池自带的"所属行业"汇总（不是概念题材，概念题材留到第二阶段）
     -> 涨停家数、炸板率、最高连板、近几日趋势 -> 阶段（萌芽/发酵/高潮/分歧/退潮）。
  3. 个股：当日涨停的股票，算题材内身位、封单占流通市值比例等，再给一个初版综合分。

所有阈值来自 config.THEME_*，都只是研报/经验转述的起点值、没有回测过，见 config.py 里的说明。
"""

from __future__ import annotations

import pandas as pd

from . import config

# ---------------------------------------------------------------------------
# 一、原始数据 -> 落库用的行
# ---------------------------------------------------------------------------


def _t(v) -> str | None:
    """封板时间统一成 6 位 HHMMSS 字符串（接口里可能被解析成数字，补零）。"""
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    return str(int(v)).zfill(6) if not isinstance(v, str) else v.zfill(6)


def _f(v):
    return None if v is None or (isinstance(v, float) and pd.isna(v)) else float(v)


def zt_rows_from_df(df: pd.DataFrame) -> list[dict]:
    return [{
        "code": r["代码"], "name": r["名称"], "industry": r["所属行业"],
        "board_count": int(r["连板数"]), "first_seal": _t(r["首次封板时间"]),
        "last_seal": _t(r["最后封板时间"]), "break_count": int(r["炸板次数"]),
        "seal_amount": _f(r["封板资金"]), "turnover_rate": _f(r["换手率"]),
        "float_cap": _f(r["流通市值"]), "total_cap": _f(r["总市值"]),
        "amount": _f(r["成交额"]), "pct_chg": _f(r["涨跌幅"]), "price": _f(r["最新价"]),
    } for _, r in df.iterrows()]


def zb_rows_from_df(df: pd.DataFrame) -> list[dict]:
    return [{
        "code": r["代码"], "name": r["名称"], "industry": r["所属行业"],
        "break_count": int(r["炸板次数"]), "first_seal": _t(r["首次封板时间"]),
        "turnover_rate": _f(r["换手率"]), "amount": _f(r["成交额"]), "pct_chg": _f(r["涨跌幅"]),
    } for _, r in df.iterrows()]


def sentiment_from_pools(pools: dict) -> dict:
    """pools 是 data_source.get_theme_pools 的返回值。拿不到的池子对应的字段留 None。"""
    s = {"zt_count": len(pools["zt"]),
         "zb_count": None if pools["zb"] is None else len(pools["zb"]),
         "dt_count": None if pools["dt"] is None else len(pools["dt"])}
    prev = pools["prev"]
    if prev is not None:
        s["prev_count"] = len(prev)
        if len(prev):
            s["prev_avg_pct"] = round(float(prev["涨跌幅"].mean()), 2)
            s["prev_up_ratio"] = round(float((prev["涨跌幅"] > 0).mean()), 3)
            lb = prev[prev["昨日连板数"] >= 2]
            s["prev_lb_count"] = len(lb)
            s["prev_lb_avg_pct"] = round(float(lb["涨跌幅"].mean()), 2) if len(lb) else None
    return s


# ---------------------------------------------------------------------------
# 二、情绪：阶段 + 警示
# ---------------------------------------------------------------------------


def classify_emotion(sent: dict, max_board: int) -> dict:
    """返回 {stage, warnings[]}。阶段只看最高连板数（config.THEME_EMOTION_BOARD_BANDS）；
    警示是一组独立的标签，取不到数据的项直接跳过，不会因为缺数据而误报。
    """
    stage = next((name for upper, name in config.THEME_EMOTION_BOARD_BANDS if max_board <= upper),
                 config.THEME_EMOTION_BOARD_BANDS[-1][1])
    warnings = []
    zt, zb, dt = sent.get("zt_count"), sent.get("zb_count"), sent.get("dt_count")
    if zt is not None and zt < config.THEME_ZT_MIN_COUNT:
        warnings.append(f"涨停家数偏少(<{config.THEME_ZT_MIN_COUNT})")
    if dt is not None and dt > config.THEME_DT_MAX_COUNT:
        warnings.append(f"跌停偏多(>{config.THEME_DT_MAX_COUNT})")
    if zt is not None and zb is not None and zt + zb > 0 and zb / (zt + zb) > config.THEME_BREAK_RATE_HIGH:
        warnings.append(f"炸板率高(>{config.THEME_BREAK_RATE_HIGH:.0%})")
    pp = sent.get("prev_avg_pct")
    if pp is not None and pp < config.THEME_PREV_PREMIUM_MIN:
        warnings.append("昨日涨停股今日平均亏钱")
    if sent.get("sh_close") is not None and sent.get("sh_ma20") is not None and sent["sh_close"] < sent["sh_ma20"]:
        warnings.append("上证低于20日线")
    return {"stage": stage, "warnings": warnings}


def build_sentiment_view(sent_rows: list[dict], zt_rows: list[dict]) -> list[dict]:
    """sent_rows: db.list_sentiment() 升序；zt_rows: 同期涨停池，用来取每天的最高连板数。"""
    max_board = {}
    for r in zt_rows:
        max_board[r["date"]] = max(max_board.get(r["date"], 0), r["board_count"] or 0)
    out = []
    for s in sent_rows:
        mb = max_board.get(s["date"], 0)
        total = (s["zt_count"] or 0) + (s["zb_count"] or 0) if s.get("zb_count") is not None else None
        out.append({
            **s, "max_board": mb,
            "break_rate": round(s["zb_count"] / total, 3) if total else None,
            **classify_emotion(s, mb),
        })
    return out


# ---------------------------------------------------------------------------
# 三、题材：按"所属行业"汇总 + 阶段
# ---------------------------------------------------------------------------


def classify_theme_stage(counts: list[int], break_rate: float | None) -> str:
    """counts: 该题材最近几个交易日（升序，最后一个是今天）的涨停家数。

    规则（先匹配先得）：
      分歧：今日涨停>=发酵起点，且题材内炸板率超过阈值；
      高潮：今日涨停>=高潮起点；
      退潮：近N日峰值>=发酵起点，今天已经跌回<发酵起点，或者只剩峰值的一半以下；
      发酵：今日涨停>=发酵起点（且没在回落）；
      萌芽：其余（今天只有1~2家，近期也没形成过规模）。
    """
    today = counts[-1]
    peak = max(counts[-config.THEME_FADE_LOOKBACK:])
    if today >= config.THEME_FERMENT_MIN and break_rate is not None and break_rate > config.THEME_DIVERGE_BREAK_RATE:
        return "分歧"
    if today >= config.THEME_CLIMAX_MIN:
        return "高潮"
    if peak >= config.THEME_FERMENT_MIN and (today < config.THEME_FERMENT_MIN or today <= peak / 2):
        return "退潮"
    if today >= config.THEME_FERMENT_MIN:
        return "发酵"
    return "萌芽"


def build_theme_view(zt_rows: list[dict], zb_rows: list[dict], dates: list[str]) -> list[dict]:
    """dates: 升序的最近若干个交易日，最后一个是"今天"。只返回今天有涨停、或近期出现
    过规模（峰值>=发酵起点）的题材，按今日涨停家数降序。
    """
    today = dates[-1]
    zt_df = pd.DataFrame(zt_rows)
    zb_df = pd.DataFrame(zb_rows)
    if zt_df.empty:
        return []
    window = dates[-config.THEME_FADE_LOOKBACK:]
    hist = zt_df[zt_df["date"].isin(window)].groupby(["industry", "date"]).size()
    zb_today = zb_df[zb_df["date"] == today].groupby("industry").size() if not zb_df.empty else pd.Series(dtype=int)
    zt_today = zt_df[zt_df["date"] == today]

    out = []
    for industry in sorted(set(hist.index.get_level_values(0))):
        counts = [int(hist.get((industry, d), 0)) for d in window]
        if counts[-1] == 0 and max(counts) < config.THEME_FERMENT_MIN:
            continue
        zb_n = int(zb_today.get(industry, 0))
        n_today = counts[-1]
        break_rate = round(zb_n / (n_today + zb_n), 3) if (n_today + zb_n) else None
        sub = zt_today[zt_today["industry"] == industry]
        leader = None
        if len(sub):
            top = sub.sort_values(["board_count", "first_seal"], ascending=[False, True]).iloc[0]
            leader = f"{top['name']}({int(top['board_count'])}板)"
        out.append({
            "industry": industry, "zt_count": n_today, "delta": n_today - counts[-2] if len(counts) >= 2 else None,
            "history": counts, "zb_count": zb_n, "break_rate": break_rate,
            "max_board": int(sub["board_count"].max()) if len(sub) else 0,
            "amount_yi": round(float(sub["amount"].sum()) / 1e8, 1) if len(sub) else 0.0,
            "leader": leader, "stage": classify_theme_stage(counts, break_rate),
        })
    out.sort(key=lambda r: (-r["zt_count"], -r["max_board"]))
    return out


# ---------------------------------------------------------------------------
# 四、个股：身位 + 封板质量 + 初版综合分
# ---------------------------------------------------------------------------


def _seal_time_score(t: str | None) -> float:
    if not t:
        return 5.0
    if t <= "093000":
        return 10.0   # 开盘/竞价就封死
    if t <= "100000":
        return 8.0
    if t <= "113000":
        return 6.0
    if t <= "140000":
        return 4.0
    return 2.0        # 尾盘偷袭


def _seal_ratio_score(ratio_pct: float | None) -> float:
    if ratio_pct is None:
        return 5.0
    return 10.0 if ratio_pct >= 5 else 8.0 if ratio_pct >= 2 else 6.0 if ratio_pct >= 0.5 else 3.0


def _turnover_score(t: float | None) -> float:
    if t is None:
        return 5.0
    if 5 <= t <= 15:
        return 10.0   # 资料里的"活跃健康区间"
    if 3 <= t < 5 or 15 < t <= 25:
        return 6.0
    return 4.0 if t < 3 else 3.0


def _liquidity_score(amount_yi: float | None) -> float:
    if amount_yi is None:
        return 5.0
    return 10.0 if amount_yi >= 5 else 8.0 if amount_yi >= 2 else 6.0 if amount_yi >= 1 else 4.0 if amount_yi >= 0.5 else 1.0


def build_stock_view(zt_rows: list[dict], theme_view: list[dict], today: str) -> list[dict]:
    """今日涨停个股榜。每只给：题材及阶段、题材内身位、封单占流通市值%、各项子分和综合分。
    综合分 = 各子分(0~10)按 config.THEME_SCORE_WEIGHTS 加权，换算成0~100；
    这只是"初版"——还缺股性/位置/量比/龙虎榜/风险项（第二阶段），也没回测过，只用来排序参考。
    """
    stage_of = {t["industry"]: t["stage"] for t in theme_view}
    count_of = {t["industry"]: t["zt_count"] for t in theme_view}
    today_rows = [r for r in zt_rows if r["date"] == today]
    w = config.THEME_SCORE_WEIGHTS

    by_industry: dict[str, list[dict]] = {}
    for r in today_rows:
        by_industry.setdefault(r["industry"], []).append(r)
    rank_of: dict[str, int] = {}
    for rows in by_industry.values():
        rows.sort(key=lambda r: (-(r["board_count"] or 0), r["first_seal"] or "999999"))
        for i, r in enumerate(rows, 1):
            rank_of[r["code"]] = i

    out = []
    for r in today_rows:
        industry = r["industry"]
        stage = stage_of.get(industry, "萌芽")
        rank = rank_of[r["code"]]
        seal_ratio = (r["seal_amount"] / r["float_cap"] * 100) if r.get("seal_amount") is not None and r.get("float_cap") else None
        amount_yi = r["amount"] / 1e8 if r.get("amount") else None
        sub = {
            "题材": config.THEME_STAGE_SCORE.get(stage, 5),
            "身位": 10.0 if rank == 1 else 8.0 if rank == 2 else 6.0 if rank == 3 else 4.0,
            "封板质量": round(0.4 * _seal_ratio_score(seal_ratio) + 0.4 * _seal_time_score(r.get("first_seal"))
                         + 0.2 * (10.0 if not r.get("break_count") else 5.0 if r["break_count"] == 1 else 2.0), 1),
            "换手": _turnover_score(r.get("turnover_rate")),
            "流动性": _liquidity_score(amount_yi),
        }
        score = sum(sub[k] * w[k] for k in w) / (sum(w.values()) * 10) * 100
        out.append({
            "code": r["code"], "name": r["name"], "industry": industry, "theme_stage": stage,
            "theme_zt_count": count_of.get(industry, len(by_industry[industry])),
            "rank_in_theme": rank, "board_count": r["board_count"], "first_seal": r["first_seal"],
            "break_count": r["break_count"], "seal_ratio": round(seal_ratio, 2) if seal_ratio is not None else None,
            "turnover_rate": r["turnover_rate"], "amount_yi": round(amount_yi, 2) if amount_yi is not None else None,
            "float_cap_yi": round(r["float_cap"] / 1e8, 1) if r.get("float_cap") else None,
            "pct_chg": r["pct_chg"], "score": round(score, 1), "sub_scores": sub, "trigger_date": today,
        })
    out.sort(key=lambda r: -r["score"])
    return out
